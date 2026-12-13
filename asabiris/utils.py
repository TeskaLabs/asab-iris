import configparser
import logging

import yaml

from .errors import ASABIrisError, ErrorCode


L = logging.getLogger(__name__)



def normalize_body(body):
	return "<!DOCTYPE html>\n<html lang="'EN'"><body><div>" + body + "</div></body></html>"


def check_config(config, section, option, log_level=logging.WARNING, logger=None):
	"""
	Fetch a required configuration option
	"""
	log = logger if logger is not None else L
	try:
		return config.get(section, option)
	except (configparser.NoOptionError, configparser.NoSectionError) as e:
		log.log(
			log_level,
			"Required configuration option is missing; set it in the service configuration section, or remove the [{}] section to disable.".format(section),
			struct_data={
				"config_section": section,
				"config_option": option,
				"error_type": e.__class__.__name__,
			},
		)
		return None


async def read_yaml(library_service, path):
	async with library_service.open(path) as b:
		if b is None:
			raise ASABIrisError(
				ErrorCode.FAILED_READ_FROM_LIBRARY,
				error_dict={"path": path},
				tech_message="Failed to read Library declaration: file is not in the Library or couldn't be read due to technical reasons",
				error_i18n_key="Declaration '{{path}}' is not in the Library or couldn't be read."
			)
		return yaml.safe_load(b.read())
