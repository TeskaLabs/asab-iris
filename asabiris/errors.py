import enum


class ASABIrisError(Exception):

	def __init__(self, error_code, error_dict=None, tech_message=None, error_i18n_key=None):
		super().__init__()
		self.ErrorCode = error_code
		self.ErrorDict = error_dict
		self.TechMessage = tech_message
		# Adds a prefix to an error key (internationalization)
		if error_i18n_key is not None:
			self.Errori18nKey = "IrisError|" + error_i18n_key
		else:
			self.Errori18nKey = "IrisError|"


class ErrorCode(enum.Enum):

	def get_i18n_name(self):
		"""
		Adds a prefix to an error name.
		"""
		return 'asab-iris|{}'.format(self.name)

	INVALID_FORMAT = 1001
	INVALID_PATH = 1002
	TEMPLATE_VARIABLE_UNDEFINED = 1003
	TEMPLATE_NOT_FOUND = 1004
	TEMPLATE_SYNTAX_ERROR = 1005
	JINJA2_ERROR = 1006
	SERVER_ERROR = 1007
	INVALID_SERVICE_CONFIGURATION = 1008
	RENDERING_ERROR = 1009
	SLACK_API_ERROR = 1010
	SMTP_CONNECTION_ERROR = 1011
	SMTP_AUTHENTICATION_ERROR = 1012
	SMTP_RESPONSE_ERROR = 1013
	SMTP_SERVER_DISCONNECTED = 1014
	SMTP_GENERIC_ERROR = 1015
	GENERAL_ERROR = 1016
	SMTP_TIMEOUT = 1017
	LIBRARY_NOT_READY = 1018
	FAILED_READ_FROM_LIBRARY = 1025
	TEMPLATE_IS_DISABLED = 1019
	AUTHENTICATION_FAILED = 1020
	SLACK_CHANNEL_NOT_FOUND = 1021
	INVALID_REQUEST = 1022
	NO_URL_CONFIGURED = 1023
	CREDENTIALS_NOT_FOUND = 1024


# Errors for which same-channel fallback will not help (pipe down or destination invalid)
LOG_ONLY_ERROR_CODES = [
	ErrorCode.SMTP_CONNECTION_ERROR,
	ErrorCode.SMTP_AUTHENTICATION_ERROR,
	ErrorCode.SMTP_RESPONSE_ERROR,
	ErrorCode.SMTP_SERVER_DISCONNECTED,
	ErrorCode.SMTP_GENERIC_ERROR,
	ErrorCode.GENERAL_ERROR,
	ErrorCode.SLACK_CHANNEL_NOT_FOUND,
	ErrorCode.SLACK_API_ERROR,
	ErrorCode.INVALID_REQUEST,
	ErrorCode.AUTHENTICATION_FAILED,
	ErrorCode.SERVER_ERROR,
]


def map_error_code_to_status(error_code):
	"""
	Maps ErrorCode values to HTTP status codes
	"""
	error_code_mapping = {
		ErrorCode.INVALID_FORMAT: 400,
		ErrorCode.JINJA2_ERROR: 400,
		ErrorCode.RENDERING_ERROR: 400,
		ErrorCode.TEMPLATE_NOT_FOUND: 404,
		ErrorCode.TEMPLATE_IS_DISABLED: 403,
		ErrorCode.SERVER_ERROR: 502,
		ErrorCode.SLACK_API_ERROR: 401,
		ErrorCode.SMTP_CONNECTION_ERROR: 502,
		ErrorCode.SMTP_AUTHENTICATION_ERROR: 401,
		ErrorCode.SMTP_RESPONSE_ERROR: 400,
		ErrorCode.SMTP_SERVER_DISCONNECTED: 502,
		ErrorCode.SMTP_GENERIC_ERROR: 400,
		ErrorCode.SMTP_TIMEOUT: 504,
		ErrorCode.INVALID_SERVICE_CONFIGURATION: 400,
		ErrorCode.LIBRARY_NOT_READY: 503,
		ErrorCode.FAILED_READ_FROM_LIBRARY: 404,
		ErrorCode.SLACK_CHANNEL_NOT_FOUND: 404,
		ErrorCode.INVALID_REQUEST: 400,
		ErrorCode.AUTHENTICATION_FAILED: 401,
	}

	return error_code_mapping.get(error_code, 400)
