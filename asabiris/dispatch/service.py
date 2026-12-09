import datetime
import logging

import asab

from ..channels import (
	CHANNELS,
	CHANNEL_EMAIL,
	CHANNEL_MATTERMOST,
	CHANNEL_MSTEAMS,
	CHANNEL_PUSH,
	CHANNEL_SLACK,
	CHANNEL_SMS
)
from ..errors import ASABIrisError, ErrorCode

#

L = logging.getLogger(__name__)

#


ERROR_TEMPLATE_PREFIXES = {
	CHANNEL_EMAIL: "/Templates/Email/",
	CHANNEL_MATTERMOST: "/Templates/Mattermost/",
	CHANNEL_MSTEAMS: "/Templates/MSTeams/",
	CHANNEL_PUSH: "/Templates/Push/",
	CHANNEL_SLACK: "/Templates/Slack/",
	CHANNEL_SMS: "/Templates/SMS/",
}


class NotificationDispatchService(asab.Service):

	def __init__(self, app, service_name="NotificationDispatchService"):
		super().__init__(app, service_name)
		"""
		One shared send path for typed messages
		Incoming data dispatch layer:
			- type >> orchestrator mapping
			- orchestrator configured >> invoke send
		"""
		self.OrchestratorResolver = {
			CHANNEL_EMAIL: self.App.SendEmailOrchestrator,
			CHANNEL_MATTERMOST: self.App.SendMattermostOrchestrator,
			CHANNEL_MSTEAMS: self.App.SendMSTeamsOrchestrator,
			CHANNEL_PUSH: self.App.SendPushOrchestrator,
			CHANNEL_SLACK: self.App.SendSlackOrchestrator,
			CHANNEL_SMS: self.App.SendSMSOrchestrator,
		}

		self.ErrorTemplates = _load_error_templates_from_config()

	async def send_notification(self, tenant, msg_type, msg):
		try:
			orchestrator = self.OrchestratorResolver[msg_type]
		except KeyError:
			raise ASABIrisError(
				ErrorCode.INVALID_FORMAT,
				tech_message="Unsupported message type '{}'. Supported types: {}.".format(msg_type, ", ".join(CHANNELS)),
				error_i18n_key="Unsupported message type '{{message_type}}'.",
				error_dict={"message_type": msg_type, "tenant": tenant},
			)

		if orchestrator is None:
			raise ASABIrisError(
				ErrorCode.INVALID_SERVICE_CONFIGURATION,
				tech_message="Notification type '{}' is not configured.".format(msg_type),
				error_i18n_key="Notification type '{{message_type}}' is not configured.",
				error_dict={"message_type": msg_type, "tenant": tenant},
			)

		# Render the template & call the relevant Service
		await orchestrator.send(msg)


	# TODO: Remove this logic when retry is introduced.
	async def send_error_notification(self, exception, service_type, msg=None):
		"""
		No hardcoded bodies. Use orchestrators + Jinja templates from [error_templates].
		- service_type: 'email' | 'mattermost' | 'slack' | 'msteams' | 'sms' | 'push'
		- msg: optional dict carrying routing (to/cc/bcc/from/tenant/attachments/topic)

		Flow:
		1. params = exception params
		2. template = [error_templates].{channel}
		3. skip if template missing
		4. skip if template path prefix wrong
		5. build IRIS-shaped msg with body={template, params} + routing from original msg
		6. orchestrator.send(payload)
		7. on failure: log only (never re-raise / never recurse)
		"""
		try:
			L.warning(
				"Notification delivery failed; attempting configured error-notification fallback.",
				struct_data={"channel": service_type, "exception_type": type(exception).__name__},
			)

			orchestrator = self.OrchestratorResolver.get(service_type)
			if service_type not in self.OrchestratorResolver:
				L.warning(
					"Error notification fallback skipped because the failed channel type is unknown.",
					struct_data={"channel": service_type},
				)
				return

			params = _build_exception_params(exception, service_type)
			msg = msg or {}

			template = self.ErrorTemplates.get(service_type)
			if template is None:
				L.info(
					"Error notification skipped because no template is configured in [error_templates].",
					struct_data={"channel": service_type},
				)
				return

			prefix = ERROR_TEMPLATE_PREFIXES[service_type]
			if not template.startswith(prefix):
				L.warning(
					"Error notification skipped because the configured template path is invalid.",
					struct_data={"channel": service_type, "template": template, "expected_prefix": prefix},
				)
				return

			payload, log_struct = _build_error_payload(service_type, msg, template, params)
			if payload is None:
				return

			try:
				L.log(
					asab.LOG_NOTICE,
					"Sending configured error notification.",
					struct_data=log_struct,
				)
				await orchestrator.send(payload)

			except ASABIrisError as e:
				L.warning(
					"Configured error notification was rejected.",
					struct_data={
						**log_struct,
						"error_code": e.ErrorCode.name if hasattr(e.ErrorCode, "name") else str(e.ErrorCode),
					},
				)

			except Exception:
				L.exception(
					"Configured error notification could not be delivered.",
					struct_data=log_struct,
				)

		except Exception:
			L.exception(
				"Unexpected failure while sending configured error notification fallback.",
				struct_data={"channel": service_type},
			)


def _now_utc_iso():
	return datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _split_csv(value):
	if not value:
		return []
	return [x.strip() for x in value.split(",") if x.strip()]


def _ensure_list(value):
	if value is None:
		return []
	if isinstance(value, (list, tuple)):
		return list(value)
	return _split_csv(value)


def _build_exception_params(exception, service_type):
	return {
		"ts_utc": _now_utc_iso(),
		"service_type": service_type,
		"exception_type": type(exception).__name__,
		"exception_message": "{}".format(exception),
	}


def _build_error_payload(service_type, msg, template, params):
	"""
	Build error-notification payload for the given channel
	"""
	body = {"template": template, "params": params}
	log_struct = {"channel": service_type}

	if service_type == CHANNEL_EMAIL:
		email_to = _ensure_list(msg.get("to"))
		if not email_to:
			L.info(
				"Error notification via email skipped because the original message has no recipients in 'to'.",
			)
			return None, None
		log_struct["recipients"] = email_to
		return {
			"to": email_to,
			"from": msg.get("from"),
			"cc": _ensure_list(msg.get("cc")),
			"bcc": _ensure_list(msg.get("bcc")),
			"attachments": _ensure_list(msg.get("attachments")),
			"body": body,
		}, log_struct

	if service_type == CHANNEL_SMS:
		to_numbers = _ensure_list(msg.get("phone"))
		if not to_numbers:
			L.info(
				"Error notification via SMS skipped because the original message has no phone recipient in 'phone'.",
			)
			return None, None
		log_struct["phone"] = to_numbers[0]
		return {
			"phone": to_numbers[0],
			"body": body,
			"tenant": msg.get("tenant"),
		}, log_struct

	if service_type == CHANNEL_MATTERMOST:
		return {
			"body": body,
			"channel_id": msg.get("channel_id"),
			"username": msg.get("username"),
			"tenant": msg.get("tenant"),
		}, log_struct

	if service_type == CHANNEL_SLACK:
		return {
			"body": body,
			"attachments": msg.get("attachments"),
			"tenant": msg.get("tenant"),
		}, log_struct

	if service_type == CHANNEL_MSTEAMS:
		return {
			"body": body,
			"tenant": msg.get("tenant"),
		}, log_struct

	if service_type == CHANNEL_PUSH:
		log_struct["topic"] = msg.get("topic")
		return {
			"topic": msg.get("topic"),
			"body": body,
			"tenant": msg.get("tenant"),
		}, log_struct

	return None, None


def _load_error_templates_from_config():
	"""
	Read [error_templates] once. Returns dict or {} if missing.
	Expected keys (any subset is fine): email, mattermost, slack, msteams, sms, push
	"""
	cfg = asab.Config
	sec = "error_templates"
	if not cfg.has_section(sec):
		L.warning(
			"[error_templates] section is missing; notification failure fallbacks are disabled. Add error_templates.* paths to enable secondary alerts.",
			struct_data={"config_section": sec},
		)
		return {}

	tpls = {}
	for key in CHANNELS:
		if cfg.has_option(sec, key):
			value = cfg.get(sec, key).strip()
			if value:
				tpls[key] = value

	for key in (CHANNEL_MSTEAMS, "teams"):
		if cfg.has_option(sec, key):
			value = cfg.get(sec, key).strip()
			if value:
				tpls[CHANNEL_MSTEAMS] = value
				break

	return tpls
