from .abc import NotificationBuilderABC
from ...errors import ASABIrisError, ErrorCode



class NotificationBuilderSMS(NotificationBuilderABC):

	def __init__(self, tenant, dest_type, dest_value, msg_body, msg_template):
		super().__init__(tenant, dest_type, dest_value, msg_body, msg_template)
		self.DefaultTemplatesFolder = "/SMS/"


	def set_destination(self):
		"""
		Normalize DestinationValue into a single phone number string
		None / "" / [] >> "" (output service may fall back to configured default), if any
		Present but unusable (e.g. 0) → INVALID_FORMAT
		"""
		value = self.DestinationValue
		# No value: do not raise >> allow potential fallback to tenant/global [sms] default
		if value is None or value == "" or value == []:
			return ""

		# TODO: asab-iris can take ONE phone number => take the first configured; discard the rest
		if isinstance(value, list):
			value = value[0]

		elif isinstance(value, str):
			value = value.split(",")[0].strip()

		elif not isinstance(value, int):
			raise ASABIrisError(
				ErrorCode.INVALID_FORMAT,
				tech_message="Invalid destination format",
				error_i18n_key="Invalid destination format.",
				error_dict={
					"tenant": self.Tenant,
					"type": self.NotificationType,
					"destination": self.DestinationValue,
				},
			)

		# Present but not a usable phone number >> do not fall back (would mis-deliver)
		# Check for "", 0, None, False, [], {}
		if not value or value == "0":
			raise ASABIrisError(
				ErrorCode.INVALID_FORMAT,
				tech_message="Invalid destination format",
				error_i18n_key="Invalid destination format.",
				error_dict={
					"tenant": self.Tenant,
					"type": self.NotificationType,
					"destination": self.DestinationValue,
				},
			)
		return str(value)


	def build_notification_dict(self):
		"""
		Example of the message structure:
		{
			"type":"sms",
			"phone": "777666555",
			"body":{
				"template":"/Templates/SMS/XXXX.md",
				"params": {
					"name": "I am testing a template"
				}
			}
		}
		"""
		template_path = self.build_template_path(self.DefaultTemplatesFolder)
		sms_notification = {
			"type": self.NotificationType,
			"phone": self.set_destination(),
			"body": {
				"template": template_path,
				"params": self.MessageBody
			}
		}

		return sms_notification
