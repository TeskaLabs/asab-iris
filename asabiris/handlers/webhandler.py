import aiohttp.web
import aiohttp.payload_streamer
import jsonata
import logging

import asab.web.rest
import asab.contextvars

from ..schemas.emailschema import email_schema
from ..schemas.mattermostschema import mattermost_schema
from ..schemas.slackschema import slack_schema
from ..schemas.smsschema import sms_schema
from ..schemas.teamsschema import teams_schema
from ..schemas.pushschema import push_schema

from ..channels import (
	CHANNEL_EMAIL,
	CHANNEL_MATTERMOST,
	CHANNEL_MSTEAMS,
	CHANNEL_PUSH,
	CHANNEL_SLACK,
	CHANNEL_SMS
)
from ..errors import ASABIrisError, map_error_code_to_status

try:
	from slack_sdk.errors import SlackApiError
except ModuleNotFoundError:
	class SlackApiError(Exception):
		pass
#

L = logging.getLogger(__name__)

#


class WebHandler(object):
	"""
	REST API for document rendering and outbound notifications.

	Each send endpoint returns `{"result": "OK"}` on success. When a channel is
	not configured, the endpoint responds with HTTP 400 and
	`{"result": "FAILED", "error": "..."}`.
	"""

	def __init__(self, app):
		self.App = app

		web_app = app.WebContainer.WebApp
		web_app.router.add_get(r"/features", self.get_features)

		web_app.router.add_put(r"/send", self.send)
		web_app.router.add_put(r"/send_email", self.send_email)
		web_app.router.add_put(r"/send_mail", self.send_email)  # This one is for backward compatibility
		web_app.router.add_put(r"/send_email_jsonata/{jsonata}", self.send_email_jsonata)
		web_app.router.add_post(r"/send_email_jsonata/{jsonata}", self.send_email_jsonata)  # PUT and POST are intetionally the same
		web_app.router.add_put(r"/render", self.render)
		web_app.router.add_put(r"/send_sms", self.send_sms)
		web_app.router.add_put(r"/send_push", self.send_push)
		web_app.router.add_put(r"/send_slack", self.send_slack)
		web_app.router.add_put(r"/send_mattermost", self.send_mattermost)
		web_app.router.add_put(r"/send_msteams", self.send_msteams)
		web_app.router.add_get(r"/authorize_ms365", self.authorize_ms365)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	async def get_features(self, request):
		"""
		List notification channels enabled in the current Iris instance.

		The response contains orchestrator names such as `email`, `slack`,
		`mattermost`, `msteams`, `sms`, `push`, and `render-report`. Channels
		that are not configured are omitted from the list.

		Example response:

		```json
		{
			"orchestrators": ["email", "slack", "render-report"]
		}
		```
		---
		tags: ['Features']
		responses:
			'200':
				description: Enabled orchestrators.
				content:
					application/json:
						schema:
							type: object
							required: [orchestrators]
							properties:
								orchestrators:
									type: array
									items:
										type: string
									example: ["email", "slack", "render-report"]
		"""
		response = {
			"orchestrators": list(self.App.enabled_orchestrators()),
		}
		return asab.web.rest.json_response(request, response)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler({"type": "object"})
	async def send(self, request, *, json_data):
		"""
		Send notifications via a unified or legacy typed JSON payload

		Unified: `destination` + `body` + optional `template`.Destinations may be
		channel targets (`email`, `slack`, `sms`, `push`, `mattermost`, `msteams`)
		or `user` / `group` (resolved by Iris)

		```json
		{
			"destination": [
				{"type": "email", "value": "tester@teskalabs.com"},
				{"type": "user", "value": "mongodb:default:XXXXXXXXXXXXXX"},
				{"type": "group", "value": "Devs"}
			],
			"body": {"name": "Ticket Updated", "ticket_id": "TEST-083"},
			"template": {"template": "Ticket Updated"}
		}
		```

		Legacy: same shapes as `/send_*`, with top-level `type`. If `type` is set,
		the unified path is not used

		Returns `{"result": "OK"|"FAILED", "sent": [...], "failed": [...]}`.
		---
		tags: ['Send']
		responses:
			'200':
				description: All notifications accepted for delivery.
			'400':
				description: Invalid payload or one or more deliveries failed.
		"""
		token = None
		sent = []
		failed = []

		try:
			tenant = json_data.get("tenant", None)
			current_tenant = asab.contextvars.Tenant.get(None)

			# Only set tenant from body if there is no tenant already set from the request context
			if tenant is not None and current_tenant is None:
				token = asab.contextvars.Tenant.set(tenant)

			msgs = await self.App.NotificationBuildService.build_messages(tenant, json_data)
			if not msgs:
				return asab.web.rest.json_response(
					request,
					response={
						"result": "FAILED",
						"error": "No notifications could be built from the request."},
					status=400,
				)

			for msg in msgs:
				msg_type = msg.pop("type", None)
				try:
					await self.App.NotificationDispatchService.send_notification(
						tenant, msg_type, msg
					)
					sent.append({"type": msg_type, "result": "OK"})

				except ASABIrisError as e:
					failed.append({
						"type": msg_type,
						"result": "FAILED",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					})

				except Exception as e:
					failed.append({"type": msg_type, "result": "FAILED", "error": str(e)})

		except ASABIrisError as e:
			return asab.web.rest.json_response(
				request,
				{
					"result": "FAILED",
					"error": e.Errori18nKey,
					"error_dict": e.ErrorDict,
					"tech_err": e.TechMessage,
				},
				status=map_error_code_to_status(e.ErrorCode),
			)

		except Exception as e:
			L.exception(
				"Unexpected error while processing send request; HTTP 400 returned to the client.",
				struct_data={
					"endpoint": "send",
					"tenant": tenant,
				},
			)
			return asab.web.rest.json_response(
				request,
				{
					"result": "FAILED",
					"error": {
						"message": str(e),
						"error_code": "GENERAL_ERROR",
					},
				},
				status=400,
			)

		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)

		if failed:
			result, status = "FAILED", 400
		else:
			result, status = "OK", 200

		return asab.web.rest.json_response(
			request,
			{"result": result, "sent": sent, "failed": failed},
			status=status,
		)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler(email_schema)
	async def send_email(self, request, *, json_data):
		"""
		Send one email defined by the request JSON payload.

		The request contract covers message content only:
		1. collect recipients and optional headers (`to`, `cc`, `bcc`, `subject`, `from`)
		2. render the email body from a template under `/Templates/Email/`
		3. optionally render or attach files from `/Templates/Attachment/` or caller-supplied Base64 content

		Transport behavior such as direct SMTP, SMTP via HTTP CONNECT proxy, or MS365
		is selected by server-side configuration and is not part of the request body.

		Example body:

		```json
		{
			"to": ["tony.montana@goodfellas.com"],
			"cc": ["jimmy.conway@goodfellas.com"],
			"bcc": ["henry.hill@goodfellas.com"],
			"subject": "Lufthansa Heist",
			"from": "jimmy.conway@goodfellas.com",
			"body": {
				"template": "/Templates/Email/test.md",
				"params": {
					"name": "Toddy Siciro"
				}
			},
			"attachments": [
				{
					"template": "/Templates/Attachment/hello.html",
					"params": {
						"name": "Michael Corleone"
					},
					"format": "pdf",
					"filename": "Alert.pdf"
				}
			]
		}
		```

		Example of an email body template:

		```text
		SUBJECT: Automated email for {{name}}

		Hi {{name}},

		This is a nice template for an email.
		It is {{time}} to leave.

		Br,
		Your automated ASAB report
		```

		On success returns `{"result": "OK"}`. Transport (SMTP, SMTP via proxy, or
		MS365) is selected by server configuration, not by the request body.

		`/send_mail` is an alias of this endpoint kept for backward compatibility.
		---
		tags: ['E-Mail']
		responses:
			'200':
				description: Email accepted for delivery.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: OK
			'400':
				description: Invalid payload, email service not configured, or SMTP/MS365 error.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									enum: [FAILED, ERROR]
								error:
									oneOf:
										- type: string
										- type: object
			'401':
				description: SMTP or MS365 authentication failed.
			'403':
				description: Template is disabled.
			'404':
				description: Template not found.
			'502':
				description: Upstream mail server error.
			'504':
				description: SMTP timeout.
		"""
		token = None
		tenant = json_data.get("tenant", None)
		current_tenant = asab.contextvars.Tenant.get(None)
		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)

		try:
			try:
				await self.App.NotificationDispatchService.send_notification(
					tenant, CHANNEL_EMAIL, json_data
				)
			except ASABIrisError as e:
				status_code = map_error_code_to_status(e.ErrorCode)
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=status_code,
				)
			except Exception as e:
				L.exception(
					"Unexpected error while processing email send request; HTTP 400 returned to the client.",
					struct_data={
						"endpoint": "send_email",
						"tenant": tenant,
						"template": json_data.get("body", {}).get("template"),
					},
				)
				return asab.web.rest.json_response(
					request,
					{
						"result": "FAILED",
						"error": {
							"message": str(e),
							"error_code": "GENERAL_ERROR",
						},
					},
					status=400,
				)
			return asab.web.rest.json_response(request, {"result": "OK"})
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	async def send_email_jsonata(self, request):
		"""
		Transform the request body with a JSONata template, then send the result via `/send_email`.

		JSONata templates live under `/Templates/JSONata/` and must evaluate to an
		object compatible with the `/send_email` request contract.

		Path parameter `{jsonata}` is the template file name without the `.txt`
		extension (for example, `alert` loads `/Templates/JSONata/alert.txt`).

		Both PUT and POST are supported and behave identically.

		Example request to `/send_email_jsonata/alert`:

		```json
		{
			"customer": "Acme Corp",
			"severity": "high"
		}
		```

		The JSONata template transforms the payload above into the `/send_email`
		shape before delivery.
		---
		tags: ['E-Mail']
		responses:
			'200':
				description: Email accepted for delivery.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: OK
			'400':
				description: Invalid JSONata template name, invalid payload, or email delivery error.
		"""
		jsonata_template = request.match_info["jsonata"]
		if '..' in jsonata_template or '/' in jsonata_template:
			raise aiohttp.web.HTTPBadRequest(text="Invalid JSONata template name.")

		async with self.App.LibraryService.open('/Templates/JSONata/' + jsonata_template + '.txt') as b:
			expr = jsonata.Jsonata(b.read().decode("utf-8"))

		json_data = expr.evaluate(await request.json())
		# TODO: Apply email_schema to the result
		token = None
		tenant = json_data.get("tenant", None) if isinstance(json_data, dict) else None
		current_tenant = asab.contextvars.Tenant.get(None)
		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)

		try:
			try:
				await self.App.NotificationDispatchService.send_notification(
					tenant, CHANNEL_EMAIL, json_data
				)
			except ASABIrisError as e:
				status_code = map_error_code_to_status(e.ErrorCode)
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=status_code,
				)
			except Exception as e:
				L.exception(
					"Unexpected error while processing email send request; HTTP 400 returned to the client.",
					struct_data={
						"endpoint": "send_email",
						"tenant": tenant,
						"template": json_data.get("body", {}).get("template") if isinstance(json_data, dict) else None,
					},
				)
				return asab.web.rest.json_response(
					request,
					{
						"result": "FAILED",
						"error": {
							"message": str(e),
							"error_code": "GENERAL_ERROR",
						},
					},
					status=400,
				)
			return asab.web.rest.json_response(request, {"result": "OK"})
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler(slack_schema)
	async def send_slack(self, request, *, json_data):
		"""
		Send a Slack message rendered from a template under `/Templates/Slack/`.

		The message can target the default configured channel, a named channel,
		or a channel/member ID. Optional attachments are supported.

		Example body:

		```json
		{
			"type": "slack",
			"body": {
				"template": "/Templates/Slack/message.md",
				"params": {
					"name": "Toddy Siciro",
					"error": "None"
				},
				"channel": "alerts"
			}
		}
		```

		On success returns `{"result": "OK"}`.
		---
		tags: ['Slack']
		responses:
			'200':
				description: Message accepted for delivery.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: OK
			'400':
				description: Invalid payload, Slack not configured, or Slack API error.
			'401':
				description: Slack authentication failed.
			'404':
				description: Template or Slack channel not found.
			'503':
				description: Slack service unavailable.
		"""
		token = None
		tenant = json_data.get("tenant", None)
		current_tenant = asab.contextvars.Tenant.get(None)
		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)

		try:
			try:
				await self.App.NotificationDispatchService.send_notification(
					tenant, CHANNEL_SLACK, json_data
				)
			except ASABIrisError as e:
				status_code = map_error_code_to_status(e.ErrorCode)
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=status_code,
				)
			except SlackApiError as e:
				raise aiohttp.web.HTTPServiceUnavailable(text="{}".format(e))
			except Exception as e:
				L.exception(
					"Unexpected error while processing Slack send request; HTTP 400 returned to the client.",
					struct_data={
						"endpoint": "send_slack",
						"tenant": tenant,
						"template": json_data.get("body", {}).get("template"),
					},
				)
				return aiohttp.web.json_response(
					{
						"result": "FAILED",
						"error": {
							"message": str(e),
							"error_code": "GENERAL_ERROR",
						},
					},
					status=400,
				)
			return asab.web.rest.json_response(request, {"result": "OK"})
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler(teams_schema)
	async def send_msteams(self, request, *, json_data):
		"""
		Send a Microsoft Teams message rendered from a template under `/Templates/MSTeams/`.

		Delivery uses the incoming webhook configured in `[msteams] webhook_url`.

		Example body:

		```json
		{
			"type": "msteams",
			"title": "Testing Iris",
			"body": {
				"template": "/Templates/MSTeams/alert.md",
				"params": {
					"message": "I am testing a template",
					"event": "Iris-Event"
				}
			}
		}
		```

		On success returns `{"result": "OK"}`.
		---
		tags: ['Microsoft Teams']
		responses:
			'200':
				description: Message accepted for delivery.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: OK
			'400':
				description: Invalid payload or Microsoft Teams not configured.
		"""
		token = None
		tenant = json_data.get("tenant", None)
		current_tenant = asab.contextvars.Tenant.get(None)
		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)

		try:
			try:
				await self.App.NotificationDispatchService.send_notification(
					tenant, CHANNEL_MSTEAMS, json_data
				)
			except ASABIrisError as e:
				status_code = map_error_code_to_status(e.ErrorCode)
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=status_code,
				)
			except Exception as e:
				L.exception(
					"Unexpected error while processing Microsoft Teams send request; HTTP 400 returned to the client.",
					struct_data={
						"endpoint": "send_msteams",
						"tenant": tenant,
						"template": json_data.get("body", {}).get("template"),
					},
				)
				return aiohttp.web.json_response(
					{
						"result": "FAILED",
						"error": {
							"message": str(e),
							"error_code": "GENERAL_ERROR",
						},
					},
					status=400,
				)
			return asab.web.rest.json_response(request, {"result": "OK"})
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler(mattermost_schema)
	async def send_mattermost(self, request, *, json_data):
		"""
		Send a Mattermost notification to a channel or as a direct message.

		Templates must live under `/Templates/Mattermost/`. Provide `channel_id`
		to post to a channel, or `username` to send a direct message. When
		neither is supplied, the configured `security_channel_id` is used.

		Example body:

		```json
		{
			"type": "mattermost",
			"channel_id": "security_channel_id",
			"body": {
				"template": "/Templates/Mattermost/message.md",
				"params": {
					"user.name": "alice",
					"event.code": "HIP_Sentinel_Fail"
				}
			}
		}
		```

		On success returns `{"result": "OK"}`.
		---
		tags: ['Mattermost']
		responses:
			'200':
				description: Message accepted for delivery.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: OK
			'400':
				description: Invalid payload or Mattermost not configured.
		"""
		token = None
		tenant = json_data.get("tenant", None)
		current_tenant = asab.contextvars.Tenant.get(None)
		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)

		try:
			try:
				await self.App.NotificationDispatchService.send_notification(
					tenant, CHANNEL_MATTERMOST, json_data)

			except ASABIrisError as e:
				status_code = map_error_code_to_status(e.ErrorCode)
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=status_code,
				)
			except Exception as e:
				L.exception(
					"Unexpected error while processing Mattermost send request; HTTP 400 returned to the client.",
					struct_data={
						"endpoint": "send_mattermost",
						"tenant": tenant,
						"template": json_data.get("body", {}).get("template"),
					},
				)
				return aiohttp.web.json_response(
					{
						"result": "FAILED",
						"error": {
							"message": str(e),
							"error_code": "GENERAL_ERROR",
						},
					},
					status=400,
				)
			return asab.web.rest.json_response(request, {"result": "OK"})
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler({"type": "object"})
	async def render(self, request, *, json_data):
		"""
		Render a template with the JSON request body and return HTML or PDF.

		Query parameters select the output format and template location. The JSON
		body supplies template parameters (Jinja variables).

		Example:

		```http
		PUT /render?format=pdf&template=/Templates/General/test.md
		Content-Type: application/json

		{
			"order_id": 123,
			"order_creation_date": "2020-01-01 14:14:52",
			"company_name": "Test Company",
			"city": "Mumbai",
			"state": "MH"
		}
		```

		Returns `text/html` when `format=html` (default) or `application/pdf`
		when `format=pdf`.
		---
		tags: ['Rendering']
		parameters: [{"name": "format", "in": "query", "description": "Output format.", "schema": {"type": "string", "enum": ["html", "pdf"], "default": "html"}}, {"name": "template", "in": "query", "required": true, "description": "Library path to the template (for example `/Templates/General/test.md`).", "schema": {"type": "string"}}]
		responses:
			'200':
				description: Rendered document.
				content:
					text/html:
						schema:
							type: string
					application/pdf:
						schema:
							type: string
							format: binary
			'400':
				description: Invalid format, invalid payload, or rendering error.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: ERROR
			'403':
				description: Template is disabled.
			'404':
				description: Template not found.
		"""
		fmt = request.query.get("format", "html")
		template = request.query.get("template", None)
		template_data = await request.json()

		tenant = json_data.get("tenant", None)
		current_tenant = asab.contextvars.Tenant.get(None)
		token = None

		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)


		# Render a body
		try:
			html = await self.App.RenderReportOrchestrator.render(template, template_data)
		except ASABIrisError as e:
			# Map ErrorCode to HTTP status codes
			status_code = map_error_code_to_status(e.ErrorCode)

			response = {
				"result": "ERROR",
				"error": e.Errori18nKey,
				"error_dict": e.ErrorDict,
				"tech_err": e.TechMessage
			}
			return aiohttp.web.json_response(response, status=status_code)
		except Exception as e:
			L.exception(
				"Unexpected error while rendering a template; HTTP 400 returned to the client.",
				struct_data={"endpoint": "render", "tenant": tenant, "template": template, "format": fmt},
			)
			response = {
				"result": "FAILED",
				"error": {
					"message": str(e),
					"error_code": "GENERAL_ERROR",
				}
			}
			return aiohttp.web.json_response(response, status=400)
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)

		# get pdf from html if present.
		if fmt == 'pdf':
			content_type = "application/pdf"
			pdf = self.App.PdfFormatterService.format(html)
		elif fmt == 'html':
			content_type = "text/html"
		else:
			raise aiohttp.web.HTTPBadRequest(text="Invalid/unknown conversion format: '{}'".format(fmt))

		return aiohttp.web.Response(
			content_type=content_type,
			body=html if content_type == "text/html" else file_sender(pdf)
		)

	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler(sms_schema)
	async def send_sms(self, request, *, json_data):
		"""
		Send an SMS message rendered from a template under `/Templates/SMS/`.

		The destination phone number is provided in the `phone` field. Long
		messages are split automatically into multiple SMS segments.

		Example body:

		```json
		{
			"phone": "123456789",
			"body": {
				"template": "/Templates/SMS/alert.md",
				"params": {
					"message": "I am testing a template",
					"event": "Iris-Event"
				}
			}
		}
		```

		On success returns `{"result": "OK"}`.
		---
		tags: ['SMS']
		responses:
			'200':
				description: SMS accepted for delivery.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: OK
			'400':
				description: Invalid payload, invalid phone number, or SMS not configured.
		"""
		token = None
		tenant = json_data.get("tenant", None)
		current_tenant = asab.contextvars.Tenant.get(None)
		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)

		try:
			try:
				await self.App.NotificationDispatchService.send_notification(
					tenant, CHANNEL_SMS, json_data
				)
			except ASABIrisError as e:
				status_code = map_error_code_to_status(e.ErrorCode)
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=status_code,
				)
			except Exception as e:
				L.exception(
					"Unexpected error while processing SMS send request; HTTP 400 returned to the client.",
					struct_data={
						"endpoint": "send_sms",
						"tenant": tenant,
						"template": json_data.get("body", {}).get("template"),
					},
				)
				return aiohttp.web.json_response(
					{
						"result": "FAILED",
						"error": {
							"message": str(e),
							"error_code": "GENERAL_ERROR",
						},
					},
					status=400,
				)
			return asab.web.rest.json_response(request, {"result": "OK"})
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)


	# TODO: check why everywhere there is @asab.web.tenant.allow_no_tenant except push (service says optional)
	@asab.web.auth.require("asab:notification:send")
	@asab.web.rest.json_schema_handler(push_schema)
	async def send_push(self, request, *, json_data):
		"""
		Send a push notification via ntfy.sh (or a self-hosted ntfy server).

		Templates must live under `/Templates/Push/`. When `topic` is omitted,
		the configured `[push] default_topic` is used.

		Example body:

		```json
		{
			"topic": "alerts",
			"body": {
				"template": "/Templates/Push/alert.txt",
				"params": {
					"title": "IRIS Alert",
					"message": "Library sync failed at {{time}}",
					"time": "2025-10-23 10:40 UTC"
				}
			},
			"tenant": "pharma-dev"
		}
		```

		On success returns `{"result": "OK"}`.
		---
		tags: ['Push Notification (ntfy.sh)']
		responses:
			'200':
				description: Push notification accepted for delivery.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: OK
			'400':
				description: Invalid payload or push service not configured.
		"""
		token = None
		tenant = json_data.get("tenant", None)
		current_tenant = asab.contextvars.Tenant.get(None)
		if tenant is not None and current_tenant is None:
			token = asab.contextvars.Tenant.set(tenant)

		try:
			try:
				await self.App.NotificationDispatchService.send_notification(
					tenant, CHANNEL_PUSH, json_data
				)
			except ASABIrisError as e:
				status_code = map_error_code_to_status(e.ErrorCode)
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=status_code,
				)
			except Exception as e:
				L.exception(
					"Unexpected error while processing push send request; HTTP 400 returned to the client.",
					struct_data={
						"endpoint": "send_push",
						"tenant": tenant,
						"topic": json_data.get("topic"),
						"template": json_data.get("body", {}).get("template"),
					},
				)
				return aiohttp.web.json_response(
					{
						"result": "FAILED",
						"error": {
							"message": str(e),
							"error_code": "GENERAL_ERROR",
						},
					},
					status=400,
				)
			return asab.web.rest.json_response(request, {"result": "OK"})
		finally:
			if token is not None:
				asab.contextvars.Tenant.reset(token)


	@asab.web.tenant.allow_no_tenant
	@asab.web.auth.require("asab:notification:send")
	async def authorize_ms365(self, request):
		"""
		Complete the Microsoft 365 delegated OAuth authorization flow.

		This endpoint serves two roles:

		1. **Initiation** (no `code` query parameter): redirects the browser to the Microsoft login page.
		2. **Callback** (`?code=...`): exchanges the authorization code for access and refresh tokens, then returns a confirmation page.

		Required only when `[m365_email] mode=delegated` and SMTP is not
		configured. The `redirect_uri` in Azure must match the public URL of
		this endpoint.

		Example initiation:

		```http
		GET /authorize_ms365
		```

		Example callback:

		```http
		GET /authorize_ms365?code=...&state=...
		```
		---
		tags: ['Microsoft 365']
		parameters: [{"name": "code", "in": "query", "required": false, "description": "Authorization code returned by Microsoft on callback.", "schema": {"type": "string"}}, {"name": "state", "in": "query", "required": false, "description": "OAuth state parameter returned by Microsoft.", "schema": {"type": "string"}}]
		responses:
			'200':
				description: Authorization completed successfully.
				content:
					text/plain:
						schema:
							type: string
			'302':
				description: Redirect to Microsoft login (initiation request).
			'400':
				description: Configuration or token exchange error.
				content:
					application/json:
						schema:
							type: object
							properties:
								result:
									type: string
									example: ERROR
			'500':
				description: M365EmailOutputService is not configured or internal error.
		"""
		# Get the actual service instance from the app
		m365_service = self.App.get_service("M365EmailOutputService")
		if m365_service is None:
			# Service not configured
			return aiohttp.web.json_response(
				{
					"result": "ERROR",
					"message": "M365EmailOutputService is not configured.",
				},
				status=500,
			)

		# 1) First call: no ?code -> redirect user to Microsoft login
		if "code" not in request.query:
			try:
				auth_url = await m365_service.build_authorization_uri()
			except ASABIrisError as e:
				# Nicely propagate Iris errors
				return aiohttp.web.json_response(
					{
						"result": "ERROR",
						"error": e.Errori18nKey,
						"error_dict": e.ErrorDict,
						"tech_err": e.TechMessage,
					},
					status=400,
				)
			# Redirect browser to Microsoft login page
			return aiohttp.web.HTTPFound(auth_url)

		# 2) Callback from Microsoft: we have ?code=...
		code = request.query["code"]
		state = request.query.get("state", None)

		try:
			await m365_service.exchange_code_for_tokens(code, state)
		except ASABIrisError as e:
			return aiohttp.web.json_response(
				{
					"result": "ERROR",
					"error": e.Errori18nKey,
					"error_dict": e.ErrorDict,
					"tech_err": e.TechMessage,
				},
				status=400,
			)
		except Exception:
			L.exception(
				"Unexpected error during Microsoft 365 OAuth token exchange on /authorize_ms365; HTTP 500 returned to the client.",
			)
			return aiohttp.web.json_response(
				{
					"result": "ERROR",
					"message": "Internal Server Error in authorize_ms365",
				},
				status=500,
			)

		# IMPORTANT: return something to the browser
		return aiohttp.web.Response(
			text=(
				"MS365 delegated authorization successful. "
				"You can close this window and retry sending the email from Iris."
			)
		)


@aiohttp.payload_streamer.streamer
async def file_sender(writer, pdf_content):
	"""
	This function will read large file chunk by chunk and send it through HTTP
	without reading them into memory
	"""
	while True:
		chunk = pdf_content.read(2048)
		if chunk is None or len(chunk) == 0:
			break
		await writer.write(chunk)
