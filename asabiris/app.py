import logging
import configparser
import os

import asab.api
import asab
import asab.web.rest
import asab.zookeeper
import asab.library
import asab.proactor
import asab.metrics

# formatters
from .config_zookeeper import apply_zookeeper_config_overrides
from .formatter.jinja import JinjaFormatterService
from .formatter.markdown import MarkdownFormatterService
from .formatter.pdf import PdfFormatterService
from .formatter.attachments import AttachmentRenderingService

# output
from .output.smtp import EmailOutputService
from .output.mattermost import MattermostOutputService
from .output.sms import SMSOutputService
from .output.msteams import MSTeamsOutputService
from .output.pushnotification import PushOutputService

# orchestrators
from .orchestration.sendemail import SendEmailOrchestrator
from .orchestration.render import RenderReportOrchestrator
from .orchestration.sendsms import SendSMSOrchestrator
from .orchestration.sendmsteams import SendMSTeamsOrchestrator
from .orchestration.sendpushnotification import SendPushOrchestrator
from .orchestration.sendmattermost import SendMattermostOrchestrator
from .orchestration.sendslack import SendSlackOrchestrator

# builder
from .build import NotificationBuildService

# dicpatcher
from .dispatch import NotificationDispatchService

from .handlers.webhandler import WebHandler
from .channels import (
	CHANNEL_EMAIL,
	CHANNEL_MATTERMOST,
	CHANNEL_MSTEAMS,
	CHANNEL_PUSH,
	CHANNEL_SLACK,
	CHANNEL_SMS
)


#

L = logging.getLogger(__name__)

#



asab.Config.add_defaults({
	"web": {
		"listen": 8896,  # Well-known port of asab iris
		"body_max_size": 31457280  # maximum size of the request body that the web server can handle.
	},
	"seacat_auth": {
		"url": "http://seacat-auth.service_id.asab"
	},
})



class ASABIRISApplication(asab.Application):
	"""
	ASAB Iris — document rendering and outbound notification microservice.

	Supports email, Slack, Mattermost, Microsoft Teams, SMS, and push
	notifications (ntfy.sh). Templates are loaded from the ASAB Library.
	"""

	def __init__(self, args=None):
		super().__init__(args=args)

		self.INSTANCE_ID = os.getenv("INSTANCE_ID", "asab-iris-1")
		self.SERVICE_ID = os.getenv("SERVICE_ID", "asab-iris")

		self.add_module(asab.proactor.Module)
		self.add_module(asab.web.Module)
		self.add_module(asab.zookeeper.Module)
		self.add_module(asab.metrics.Module)

		# Locate the web service
		self.WebService = self.get_service("asab.WebService")
		self.WebContainer = self.WebService.WebContainer
		self.WebContainer.WebApp.middlewares.append(
			asab.web.rest.JsonExceptionMiddleware

		)

		self.ProactorService = self.get_service("asab.ProactorService")

		# Initialize Sentry.io
		if asab.Config.has_section("sentry"):
			import asab.sentry as asab_sentry
			self.SentryService = asab_sentry.SentryService(self)

		if 'zookeeper' in asab.Config.sections():
			self.ZooKeeperService = self.get_service("asab.ZooKeeperService")
			self.ZooKeeperContainer = asab.zookeeper.ZooKeeperContainer(self.ZooKeeperService, 'zookeeper')
		else:
			self.ZooKeeperContainer = None

		apply_zookeeper_config_overrides(self)

		# Initialize library service
		self.LibraryService = asab.library.LibraryService(
			self,
			"LibraryService",
		)

		# Initialize API service
		self.ASABApiService = asab.api.ApiService(self)
		self.ASABApiService.initialize_web()
		if 'zookeeper' in asab.Config.sections():
			self.ASABApiService.initialize_zookeeper()

		# formatter
		self.MarkdownFormatterService = MarkdownFormatterService(self)
		self.PdfFormatterService = PdfFormatterService(self)
		self.JinjaFormatterService = JinjaFormatterService(self)
		self.AttachmentRenderingService = AttachmentRenderingService(self)

		# Initialize TenantConfigExtractionService if present
		if asab.Config.has_section("tenant_config"):
			from .tenantconfiguration.tenant_config import TenantConfigExtractionService
			self.TenantConfigExtractionService = TenantConfigExtractionService(self)
		else:
			self.TenantConfigExtractionService = None

		# output services
		# SMTP
		try:
			host = asab.Config.get("smtp", "host")
		except (configparser.NoSectionError, configparser.NoOptionError):
			host = ""

		if host:
			# register under SmtpService so orchestrator can find it
			self.EmailOutputService = EmailOutputService(self, service_name="SmtpService")
		else:
			self.EmailOutputService = None

		if 'slack' in asab.Config.sections():
			try:
				from .output.slack import SlackOutputService
			except ModuleNotFoundError as e:
				L.warning(
					"Slack is configured in [slack] but the slack_sdk package is not installed; Slack notifications are disabled. Install slack_sdk or remove the [slack] section.",
					struct_data={"config_section": "slack", "missing_dependency": getattr(e, "name", "slack_sdk")},
				)
				self.SlackOutputService = None
				self.SendSlackOrchestrator = None
			else:
				# Initialize the SlackOutputService
				self.SlackOutputService = SlackOutputService(self)
				self.SendSlackOrchestrator = SendSlackOrchestrator(self)

		else:
			# If the slack section is not present in the config, set both services to None
			self.SlackOutputService = None
			self.SendSlackOrchestrator = None

		if 'mattermost' in asab.Config.sections():
			self.MattermostOutputService = MattermostOutputService(self)
			if not self.MattermostOutputService.IsConfigured:
				self.SendMattermostOrchestrator = None
			else:
				self.SendMattermostOrchestrator = SendMattermostOrchestrator(self)
		else:
			self.MattermostOutputService = None
			self.SendMattermostOrchestrator = None

		if 'msteams' in asab.Config.sections():
			# Initialize the MSTeamsOutputService
			self.MSTeamsOutputService = MSTeamsOutputService(self)
			if self.MSTeamsOutputService.TeamsWebhookUrl is None:
				# If client is None, disable MSTeams orchestrator as well
				self.SendMSTeamsOrchestrator = None
			else:
				# If the TeamsWebhookUrl is valid, initialize the orchestrator
				self.SendMSTeamsOrchestrator = SendMSTeamsOrchestrator(self)
		else:
			self.SendMSTeamsOrchestrator = None
			self.MSTeamsOutputService = None

		if 'sms' in asab.Config.sections():
			self.SMSOutputService = SMSOutputService(self)
			self.SendSMSOrchestrator = SendSMSOrchestrator(self)
		else:
			self.SendSMSOrchestrator = None

		push_url = (asab.Config.get("push", "url", fallback="") or "").strip()
		if push_url:
			self.PushOutputService = PushOutputService(self)
			self.SendPushOrchestrator = SendPushOrchestrator(self)
		else:
			self.PushOutputService = None
			self.SendPushOrchestrator = None

		# MS 365 output service
		if "m365_email" in asab.Config.sections():
			try:
				from .output.ms365 import M365EmailOutputService
			except ModuleNotFoundError as e:
				L.warning(
					"Microsoft 365 email is configured in [m365_email] but required dependencies are missing; MS365 email output is disabled. Install msal and requests or remove the [m365_email] section.",
					struct_data={"config_section": "m365_email", "missing_dependency": getattr(e, "name", None)},
				)
				self.M365EmailOutputService = None
			else:
				m365 = M365EmailOutputService(self)
				self.M365EmailOutputService = m365 if getattr(m365, "is_configured", False) else None
		else:
			self.M365EmailOutputService = None

		# Single email orchestrator (SMTP or MS 365)
		if self.M365EmailOutputService or self.EmailOutputService:
			self.SendEmailOrchestrator = SendEmailOrchestrator(self)
		else:
			self.SendEmailOrchestrator = None

		# Orchestrators
		self.RenderReportOrchestrator = RenderReportOrchestrator(self)

		self.WebHandler = WebHandler(self)

		self.NotificationBuildService = NotificationBuildService(self)
		self.NotificationDispatchService = NotificationDispatchService(self)

		self.TenantService = asab.web.tenant.TenantService(self, strict=False)

		# AuthService is required by asab.web.authz.required decorator
		# Initialize authorization after ASABApiService.initialize_zookeeper() to get DiscoveryService into auth module
		# WebContainer has authorization middleware installed already
		self.AuthService = asab.web.auth.AuthService(self)

		# Apache Kafka consumption is conditional
		if "kafka" in asab.Config.sections():
			from .handlers.kafkahandler import KafkaHandler
			self.KafkaHandler = KafkaHandler(self)
		else:
			L.warning(
				"No [kafka] section configured; running this instance without Kafka alert consumption (API only).",
				struct_data={
					"service_id": self.SERVICE_ID,
					"instance_id": self.INSTANCE_ID,
				},
			)

		self.DiscoveryService = self.get_service("asab.DiscoveryService")

	def enabled_orchestrators(self):
		if self.SendEmailOrchestrator is not None:
			yield CHANNEL_EMAIL
		if self.SendSlackOrchestrator is not None:
			yield CHANNEL_SLACK
		if self.SendMattermostOrchestrator is not None:
			yield CHANNEL_MATTERMOST
		if self.SendMSTeamsOrchestrator is not None:
			yield CHANNEL_MSTEAMS
		if self.SendSMSOrchestrator is not None:
			yield CHANNEL_SMS
		if self.RenderReportOrchestrator is not None:
			yield "render-report"
		if self.SendPushOrchestrator is not None:
			yield CHANNEL_PUSH
