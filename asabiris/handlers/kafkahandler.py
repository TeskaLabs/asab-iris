import asyncio
import configparser
import json
import logging
import sys
import time

from aiokafka import AIOKafkaConsumer
import aiokafka.errors

import asab
import asab.contextvars


from ..errors import ASABIrisError, LOG_ONLY_ERROR_CODES

#

L = logging.getLogger(__name__)

#



class KafkaHandler(asab.Service):

	def __init__(self, app, service_name="KafkaHandler"):
		super().__init__(app, service_name)
		self.NotificationDispatchService = app.NotificationDispatchService

		self.KafkaTopic = check_config(asab.Config, "kafka", "topic")
		self.KafkaGroupId = check_config(asab.Config, "kafka", "group_id")
		self.KafkaBootstrapServers = check_config(asab.Config, "kafka", "bootstrap_servers").split(",")
		self.create_consumer()
		self.Task = None


	def create_consumer(self):
		"""
		Create (or recreate) the Kafka consumer.

		At this point the consumer knows nothing about Kafka availability yet:
		- does not open sockets
		- does not resolve brokers
		- does not fetch metadata
		"""
		# First run of the consumer group: starts from the earliest offset
		# Subsequent runs: resumes from last committed offsets (ignores auto offset reset)
		self.Consumer = AIOKafkaConsumer(
			self.KafkaTopic,
			group_id=self.KafkaGroupId,
			bootstrap_servers=self.KafkaBootstrapServers,
			loop=self.App.Loop,
			retry_backoff_ms=10000,
			auto_offset_reset="earliest",
		)
		return self.Consumer


	async def initialize(self, app):
		await self.start_kafka_consumer()
		await self.start_consuming_notifications()


	async def finalize(self, app):
		try:
			await self.Consumer.stop()
		except Exception:
			pass
		if self.Task and self.Task.done():
			exception = self.Task.exception()
			if exception is not None:
				L.warning(
					"Kafka alert notification consumer task ended with an unhandled exception; new Kafka messages may not be processed until the service is restarted.",
					struct_data={"error_type": type(exception).__name__},
				)


	async def start_kafka_consumer(self, delay=0, attempt=1):
		"""
		Start the Kafka consumer
		Recreat after a failed or timed-out start
		"""
		timeout = 20
		next_delay = 60

		await asyncio.sleep(delay)

		while True:
			start_task = asyncio.create_task(self.Consumer.start())

			try:
				# aiokafka may already have created some internal states >>
				# metadata fetcher + heartbeat + group coordinator + fetcher
				# Partially initialized client => "Did you call start twice?" on next retry
				# Recreate kafka client after cleanup
				# Timeout without implicitly cancelling kafka_client.start() => shield()
				# Timeout the wait, not the operation
				await asyncio.wait_for(asyncio.shield(start_task), timeout=timeout)

				L.log(
					asab.LOG_NOTICE, "Kafka consumer started.",
					struct_data={
						"attempt": attempt,
						"bootstrap_servers": self.KafkaBootstrapServers,
						"topic": self.KafkaTopic,
						"group_id": self.KafkaGroupId,
					},
				)
				return

			except (asyncio.TimeoutError, aiokafka.errors.KafkaConnectionError, OSError) as e:
				L.error(
					"Kafka consumer start failed; will retry in {}.".format(next_delay),
					struct_data={
						"attempt": attempt,
						"error_type": e.__class__.__name__,
						"reason": str(e),
						"bootstrap_servers": self.KafkaBootstrapServers,
						"topic": self.KafkaTopic,
						"group_id": self.KafkaGroupId,
					},
				)

			except Exception as e:
				L.error(
					"Kafka consumer start failed (unexpected); will retry in {}.".format(next_delay),
					struct_data={
						"attempt": attempt,
						"error_type": e.__class__.__name__,
						"reason": str(e),
						"bootstrap_servers": self.KafkaBootstrapServers,
						"topic": self.KafkaTopic,
						"group_id": self.KafkaGroupId,
					},
				)

			# CLEANUP PHASE
			# Timeout means cancellation, not a clean failure => cleanup is needed
			# Make sure retry won't run while the previous start is still dying

			if not start_task.done():
				start_task.cancel()

			# Finish the start() coroutine cleanly; task.cancel() does not stop
			# it immediately. Swallow failures already on the task.
			try:
				await start_task
			except (asyncio.CancelledError, Exception):
				pass

			# stop() closes partially started background tasks
			# but does not make the instance restartable
			try:
				await self.Consumer.stop()
			except Exception:
				# client never fully started / already closed >> safe to ignore
				pass

			self.create_consumer()
			attempt += 1
			await asyncio.sleep(next_delay)


	async def start_consuming_notifications(self):
		"""
		Start processing from Kafka topic
		"""
		if self.Task is None:
			self.Task = asyncio.ensure_future(self.consume(), loop=self.App.Loop)


	async def consume(self):
		async for msg in self.Consumer:
			try:
				msg = msg.value.decode("utf-8")
				msg = json.loads(msg)
			except (UnicodeDecodeError, json.JSONDecodeError) as e:
				L.warning(
					"Kafka alert message is not valid UTF-8 JSON; message was skipped. Verify the producer publishes JSON to the configured topic.",
					struct_data={"topic": self.KafkaTopic, "error_type": e.__class__.__name__},
				)
				continue
			try:
				await self.dispatch(msg)
			except Exception:
				L.exception(
					"Unexpected error while dispatching a Kafka alert notification; message processing stopped for this payload.",
					struct_data={"topic": self.KafkaTopic, "message_type": msg.get("type") if isinstance(msg, dict) else None},
				)


	async def dispatch(self, msg):
		tenant = None
		token = None

		# Set tenant context from Kafka message body (if present)
		try:
			if isinstance(msg, dict):
				tenant = msg.get("tenant")
				if tenant is None:
					tenant = msg.get("body", {}).get("tenant")

			current_tenant = asab.contextvars.Tenant.get(None)
			if tenant is not None and current_tenant is None:
				token = asab.contextvars.Tenant.set(tenant)

		except Exception as e:
			L.warning(
				"Could not set tenant context from Kafka message; notification will use global configuration.",
				struct_data={"tenant": tenant, "error_type": e.__class__.__name__},
			)

		try:
			notifications = await self.App.NotificationBuildService.build_notifications(tenant, msg)
			if not notifications:
				L.error(
					"Kafka message produced no notifications",
					struct_data={"tenant": tenant}
				)
				return

			for built in notifications:
				msg_type = built.pop("type", None)
				try:
					await self.NotificationDispatchService.send_notification(
						tenant, msg_type, built
					)
				# TODO: This part will be gone when retry logic is introduced.
				except ASABIrisError as e:
					# Provider/destination broken; no point in sending error notification
					if e.ErrorCode in LOG_ONLY_ERROR_CODES:
						L.warning(
							"Notification failed on an unrecoverable channel error; skipping error-notification fallback.",
							struct_data={
								"message_type": msg_type,
								"error_code": e.ErrorCode.name,
								"tech_message": e.TechMessage,
								"error_dict": e.ErrorDict,
							},
						)
						continue
					# Iris/content failure, same routing, [error_templates]
					await self.NotificationDispatchService.send_error_notification(
						e.TechMessage, msg_type, built
					)
				# Iris/content failure, same routing, [error_templates]
				except Exception as e:
					await self.NotificationDispatchService.send_error_notification(
						e, msg_type, built
					)

		except ASABIrisError as e:
			L.error(
				e.ErrorCode.get_i18n_name(),
				struct_data=(e.ErrorDict or {}) | {"tech_message": e.TechMessage}
			)

		except Exception as e:
				L.error(
					"Failed to build and send notifications.",
					struct_data={"tenant": tenant, "error_type": e.__class__.__name__},
				)

		finally:
			if token is not None:
				try:
					asab.contextvars.Tenant.reset(token)
				except Exception:
					L.exception(
						"Failed to reset tenant context after processing a Kafka alert notification; subsequent messages may inherit the wrong tenant.",
						struct_data={"tenant": tenant},
					)


def check_config(config, section, parameter):
	"""
	Application object checks for [kafka] config
	At this stage Kafka consumption is required
	Incomplete config must not leave the service running API-only
	"""
	try:
		value = config.get(section, parameter)

	except configparser.NoSectionError:
		L.critical(
			"Missing configuration section. Exiting.",
			struct_data={"section": section},
		)
		time.sleep(10)  # docker infinite rebuild policy; blocks app for 10 sec
		sys.exit(1)

	except configparser.NoOptionError:
		L.critical(
			"Missing configuration parameter. Exiting.",
			struct_data={"section": section, "parameter": parameter},
		)
		time.sleep(10)  # docker infinite rebuild policy; blocks app for 10 sec
		sys.exit(1)

	if not value or not str(value).strip():
		L.critical(
			"Empty configuration parameter. Exiting.",
			struct_data={"section": section, "parameter": parameter},
		)
		time.sleep(10)  # docker infinite rebuild policy; blocks app for 10 sec
		sys.exit(1)

	return value
