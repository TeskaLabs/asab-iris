import asyncio
import configparser
import json
import logging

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
		self.Task = None
		self.Consumer = None  # Ensure Consumer is always initialized
		self.KafkaTopic = None
		self.KafkaGroupId = None
		self.KafkaBootstrapServers = None
		self.NotificationDispatchService = app.NotificationDispatchService

		try:
			topic = check_config(asab.Config, "kafka", "topic")
			group_id = check_config(asab.Config, "kafka", "group_id")
			bootstrap_servers = check_config(asab.Config, "kafka", "bootstrap_servers")

			if not topic or not group_id or not bootstrap_servers:
				L.warning(
					"Kafka consumer is not starting because [kafka] is incomplete. Configure topic, group_id, and bootstrap_servers, or remove [kafka] to disable alert consumption.",
					struct_data={"topic": topic, "group_id": group_id, "bootstrap_servers": bootstrap_servers},
				)
				return

			self.KafkaTopic = topic
			self.KafkaGroupId = group_id
			self.KafkaBootstrapServers = bootstrap_servers.split(",")

			self.Consumer = AIOKafkaConsumer(
				topic,
				group_id=group_id,
				bootstrap_servers=self.KafkaBootstrapServers,
				loop=self.App.Loop,
				retry_backoff_ms=10000,
				auto_offset_reset="earliest",
			)

		except Exception as e:
			L.error(
				"Kafka consumer failed to initialize; alert notifications from Kafka will not be processed. Check [kafka] settings and broker connectivity.",
				struct_data={"error_type": e.__class__.__name__},
				exc_info=True,
			)
			self.Consumer = None


	async def initialize(self, app):
		if self.Consumer is None:
			L.warning(
				"Kafka consumer was not created during startup; skipping Kafka connection. Review earlier ERROR/WARNING logs for the root cause.",
			)
			return

		max_retries = 5
		initial_delay = 5  # Initial delay in seconds
		max_delay = 300  # Maximum delay in seconds (5 minutes)
		delay = initial_delay

		for attempt in range(max_retries):
			try:
				await self.Consumer.start()
				break
			except aiokafka.errors.KafkaConnectionError as e:
				L.warning(
					"Kafka broker connection failed; retrying consumer startup.",
					struct_data={
						"attempt": attempt + 1,
						"max_attempts": max_retries,
						"retry_delay_seconds": delay,
						"bootstrap_servers": self.KafkaBootstrapServers,
						"topic": self.KafkaTopic,
						"group_id": self.KafkaGroupId,
						"error_type": e.__class__.__name__,
					},
				)
				await asyncio.sleep(delay)
				delay = min(delay * 2, max_delay)
		else:
			L.error(
				"Kafka consumer could not connect after all retry attempts; alert notifications from Kafka will not be processed. Verify bootstrap_servers, network access, and broker health.",
				struct_data={"max_attempts": max_retries, "bootstrap_servers": self.KafkaBootstrapServers, "topic": self.KafkaTopic, "group_id": self.KafkaGroupId},
			)
			return

		self.Task = asyncio.ensure_future(self.consume(), loop=self.App.Loop)


	async def finalize(self, app):
		if self.Consumer is not None:
			await self.Consumer.stop()
		if self.Task and self.Task.done():
			exception = self.Task.exception()
			if exception is not None:
				L.warning(
					"Kafka alert notification consumer task ended with an unhandled exception; new Kafka messages may not be processed until the service is restarted.",
					struct_data={"error_type": type(exception).__name__},
				)


	async def consume(self):
		if self.Consumer is None:
			return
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
	try:
		value = config.get(section, parameter)
		return value
	except (configparser.NoOptionError, configparser.NoSectionError) as e:
		L.error(
			"Required Kafka configuration option is missing; Kafka consumer will not start. Add the missing option to [kafka] or remove the [kafka] section to disable Kafka.",
			struct_data={"config_section": section, "config_option": parameter, "error_type": e.__class__.__name__},
		)
		return None
