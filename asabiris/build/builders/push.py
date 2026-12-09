from .abc import NotificationBuilderABC
from ...errors import ASABIrisError, ErrorCode



class NotificationBuilderPush(NotificationBuilderABC):

	def __init__(self, tenant, dest_type, dest_value, msg_body, msg_template):
		super().__init__(tenant, dest_type, dest_value, msg_body, msg_template)
		self.DefaultTemplatesFolder = "/Push/"


	def set_destination(self):
		"""
		Normalize DestinationValue into a single push topic
		"""
		if not self.DestinationValue:
			return

		value = None
		if isinstance(self.DestinationValue, list):
			value = self.DestinationValue[0]
		elif isinstance(self.DestinationValue, str):
			value = self.DestinationValue.split(",")[0].strip()

		if isinstance(value, str) and value:
			return value

		raise ASABIrisError(
			ErrorCode.INVALID_FORMAT,
			tech_message="Invalid destination format",
			error_i18n_key="Invalid destination format.",
			error_dict={
				"tenant": self.Tenant,
				"type": self.NotificationType,
				"destination": self.DestinationValue
			},
		)


	def build_notification_dict(self):
		"""
		Example of the message structure:
		{
			"type":"push",
			"topic": "tickets",
			"body":{
				"template":"/Templates/Push/XXXX.md",
				"params": {
					"name": "I am testing a template"
				}
			}
		}
		"""
		template_path = self.build_template_path(self.DefaultTemplatesFolder)
		push_notification = {
			"type": self.NotificationType,
			"topic": self.set_destination(),
			"body": {
				"template": template_path,
				"params": self.MessageBody
			}
		}

		return push_notification
