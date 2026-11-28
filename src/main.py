# Standard libraries
import logging
import os
import sys
from typing import Optional

# Third-party libraries
import jsonschema
import requests

# Custom modules
import config
import filesystem
import plex_client
import webhook
from observability import setup_logging, MetricsCollector
import replacement_protection
from replacement_protection import LibraryProtection
from run_lock import RunLock, RunLockTimeout

DEFAULT_MIN_FILES = 0
DEFAULT_MIN_THRESHOLD = 90

# Per-library outcomes, recorded in library['status'] by process_library
STATUS_EMPTIED = 'emptied'
STATUS_DRY_RUN = 'dry_run'    # every check passed; trash was not emptied because dry_run is on
STATUS_DEFERRED = 'deferred'  # skipped safely and expected to succeed later (e.g. Plex is scanning)
STATUS_FAILED = 'failed'

def sum_path_file_counts(paths: list[str], logger: logging.Logger) -> int:
    """Sum the file counts across multiple directories.
    
    Args:
        paths: List of directory paths.
        logger: Logger instance for logging messages.
        
    Returns:
        Total number of files across all specified directories.
    """
    total_count = 0
    for path in paths:
        is_valid_dir, error = filesystem.is_valid_directory(path)
        if not is_valid_dir:
            raise ValueError(f'Directory "{path}" is invalid or inaccessible: {error}')
        count = filesystem.get_file_counts(path)
        logger.debug(f'Number of files in "{path}": {count}')
        total_count += count
    return total_count

def is_dirs_valid(directories: list[str], logger: logging.Logger) -> bool:
    """Check the validity of directories as specified in the configuration data.
    
    Verify each directory exists and is readable.
    
    Args:
        directories: List of directory paths to validate.
        logger: Logger instance for logging messages.
        
    Returns:
        True if all directories are valid and accessible, False otherwise.
    """
    for path in directories:
        is_valid_dir, error = filesystem.is_valid_directory(path)
        if not is_valid_dir:
            logger.error(f'Directory "{path}" is invalid or inaccessible: {error}')
            return False
        logger.debug(f'Directory "{path}" is valid and accessible.')
    return True


def get_section_media_counts(plex: plex_client.PlexClient, sections: dict[str, str], logger: logging.Logger) -> dict[str, int]:
    """Get media counts for each Plex section.
    
    Args:
        plex: PlexClient instance.
        sections: Mapping of section names to their keys.
        logger: Logger instance for logging messages.
    Returns:
        Mapping of section names to their media counts.
    """
    section_media_counts = dict()
    # ex: Section: Movies, Key: 1, Media Count: 1200
    for section, key in sections.items():
        media_count = plex.get_library_size(key)
        section_media_counts[section] = media_count
        logger.info(f'Plex Section: {section}, Size: {media_count}')
    return section_media_counts


def get_section_file_counts(all_media_info: list[dict], logger: logging.Logger) -> dict[str, int]:
    """Get file counts for each Plex section based on configured library paths.
    
    Args:
        all_media_info: List of dictionaries containing media information for each section.
        logger: Logger instance for logging messages.
    Returns:
        Mapping of section names to their file counts.
    """
    section_file_counts = dict()
    for library in all_media_info:
        section_name = library['name']
        paths = library['path']
        if isinstance(paths, str):
            paths = [paths]
        try:
            file_counts = sum_path_file_counts(paths, logger)
        except ValueError as e:
            # Leave this library out; process_library fails it via is_dirs_valid
            # while the other libraries are still processed.
            logger.error(f'Could not count files for library "{section_name}": {e}')
            continue
        section_file_counts[section_name] = file_counts
    return section_file_counts


def _set_status(library: dict, status: str, reason: Optional[str] = None, retry: bool = True) -> bool:
    """Record a library's outcome and return whether it counts as processed successfully.

    ``retry=False`` marks a deferral that cannot resolve on its own soon (for example an
    entry waiting for a download), so webhook-triggered runs stop re-checking it until the
    next event or scheduled run.
    """
    library['status'] = status
    library['reason'] = reason
    library['retry'] = retry
    return status in (STATUS_EMPTIED, STATUS_DRY_RUN)

def process_library(plex: plex_client.PlexClient, library: dict, logger: logging.Logger, dry_run: bool = False,
                    protection: Optional[LibraryProtection] = None) -> bool:
    """Process a single library: validate and empty trash if checks pass.
    
    The outcome is also recorded in ``library['status']`` (one of the ``STATUS_*``
    constants) with an explanation in ``library['reason']``.

    Args:
        plex: PlexClient instance.
        library: Library configuration dictionary.
        logger: Logger instance.
        dry_run: Run every check but do not empty the trash.
        protection: Optional replacement protection for this library.
        
    Returns:
        True if successful (or would have been, in dry-run mode), False otherwise.
    """
    # All valid directories and are accessible
    if not is_dirs_valid(library['path'], logger):
        logger.error(f'One or more directories for library "{library["name"]}" are invalid or inaccessible.')
        return _set_status(library, STATUS_FAILED, 'Directories are invalid or inaccessible')
    logger.info(f'All directories for library "{library["name"]}" are valid and accessible.')
    # Minimum file counts
    if library.get('file_count', -1) < library.get('min_files', DEFAULT_MIN_FILES):
        logger.error(f'File counts for library "{library["name"]}" are not met (actual {library.get("file_count", -1)}, minimum {library.get("min_files", DEFAULT_MIN_FILES)}).')
        return _set_status(library, STATUS_FAILED, 'Minimum file count not met')
    logger.info(f'File counts for library "{library["name"]}" are met (actual {library.get("file_count", -1)}, minimum {library.get("min_files", DEFAULT_MIN_FILES)}).')
    # Minimum file count thresholds
    expected_media_count = library.get('media_count', 0)
    actual_file_count = library.get('file_count', 0)
    min_threshold = library.get('min_threshold', DEFAULT_MIN_THRESHOLD)
    actual_percentage = (actual_file_count / expected_media_count * 100) if expected_media_count > 0 else 0
    if actual_percentage < min_threshold:
        logger.error(f'File count thresholds for library "{library["name"]}" are not met (actual {actual_percentage:.2f}%, minimum {min_threshold}%).')
        return _set_status(library, STATUS_FAILED, 'File count threshold not met')
    logger.info(f'File count thresholds for library "{library["name"]}" are met (actual {actual_percentage:.2f}%, minimum {min_threshold}%).')
    section_name = library['name']
    section_key = library['section_key']
    if not section_key:
        logger.error(f'Section "{section_name}" not found in Plex library sections.')
        return _set_status(library, STATUS_FAILED, 'Section not found in Plex')
    is_refreshing = plex.is_library_section_refreshing(section_key)
    if is_refreshing:
        logger.warning(f'Section "{section_name}" is currently refreshing. Skipping trash emptying.')
        return _set_status(library, STATUS_DEFERRED, 'Plex is scanning the library')
    if protection is not None:
        check = protection.check(plex)
        if not check.safe:
            logger.warning(f'Replacement protection is deferring trash emptying for library "{section_name}": {check.reason}.')
            return _set_status(library, STATUS_DEFERRED, check.reason, retry=check.retry)
        logger.info(f'Replacement protection: no entries in library "{section_name}" are awaiting replacement.')
    if dry_run:
        logger.info(f'Dry run: all validation checks passed for library "{library["name"]}". Trash would be emptied.')
        return _set_status(library, STATUS_DRY_RUN)
    # Re-validate right before the destructive call: a scan or new deletion since the
    # protection check could add entries that were never evaluated.
    if protection is not None and not protection.unchanged(plex, check.fingerprint):
        logger.warning(f'Plex trash for library "{section_name}" changed during validation. Skipping trash emptying.')
        return _set_status(library, STATUS_DEFERRED, 'Plex trash changed during validation')
    logger.info(f'All validation checks passed for library "{library["name"]}". Emptying trash...')
    success = plex.empty_section_trash(section_key)
    if success:
        logger.info(f'Successfully emptied trash for section "{section_name}".')
    else:
        logger.error(f'Failed to empty trash for section "{section_name}".')
        return _set_status(library, STATUS_FAILED, 'Plex did not confirm emptying the trash')
    return _set_status(library, STATUS_EMPTIED) # Successfully processed library


def run_cleanup(
    config_data: dict,
    logger: Optional[logging.Logger] = None,
    metrics_collector: Optional[MetricsCollector] = None,
    library_names: Optional[list[str]] = None,
    trigger: str = 'scheduled',
    run_details: Optional[dict] = None
) -> tuple[int, dict[str, dict]]:
    """Validate and empty trash for configured libraries while holding the run lock.

    Scheduled runs and webhook-triggered runs share the lock, so only one run
    validates and empties trash at a time.

    Args:
        config_data: Configuration dictionary loaded from config file.
        logger: Logger instance for logging messages. If None, uses root logger.
        metrics_collector: Optional metrics collector for observability.
        library_names: Only process these configured libraries (default: all).
        trigger: What started the run, recorded in metrics.
        run_details: Optional extra fields recorded on the metrics run entry.

    Returns:
        Tuple of the exit code (0 success, 1 partial failure, 2 complete failure)
        and a mapping of library names to their ``status`` and ``reason``.
    """
    if logger is None:
        logger = logging.getLogger(__name__)
    try:
        with RunLock():
            return _run_cleanup(config_data, logger, metrics_collector, library_names, trigger, run_details)
    except RunLockTimeout as e:
        logger.error(f'Skipping run: {e}')
        return 1, {}


def _run_cleanup(
    config_data: dict,
    logger: logging.Logger,
    metrics_collector: Optional[MetricsCollector],
    library_names: Optional[list[str]],
    trigger: str,
    run_details: Optional[dict]
) -> tuple[int, dict[str, dict]]:
    """Body of run_cleanup, called with the run lock held."""
    if metrics_collector:
        metrics_collector.start_run(trigger, run_details)

    dry_run = bool(config_data.get('settings', {}).get('dry_run', False))
    if dry_run:
        logger.warning('Dry run is enabled: all checks run, but trash will not be emptied.')

    # Store libraries info for logic checks and persistent storage of data
    # during the run. Copies keep per-run state (counts, status) out of the
    # configuration, which a long-running webhook server reuses between runs.
    for library in config_data.get('libraries', []):
        if isinstance(library['path'], str):
            library['path'] = [library['path']]
    all_media_info = [
        dict(library) for library in config_data.get('libraries', [])
        if library_names is None or library['name'] in library_names
    ]
    # Check if directories all are accessible and have minimum file counts
    # Exit if validation fails
    plex = plex_client.PlexClient(
        base_url = os.getenv('PLEX_URL'),
        token=os.getenv('PLEX_TOKEN')
    )
    # Set up Plex client and retrieve library sections
    sections = plex.get_library_sections()
    logger.debug(f'Plex library sections: {sections}')

    # Get media counts for each configured Plex section
    configured_sections = {
        library['name']: sections[library['name']]
        for library in all_media_info if library['name'] in sections
    }
    section_media_counts = get_section_media_counts(plex, configured_sections, logger)

    # Get file counts for each configured library path or path array
    section_file_counts = get_section_file_counts(all_media_info, logger)

    # Combine section file counts and media counts into all_media_info
    failed_libraries = []
    successful_libraries = []
    deferred_libraries = []
    statuses = {}

    for library in all_media_info:
        library['file_count'] = section_file_counts.get(library['name'], 0)
        library['media_count'] = section_media_counts.get(library['name'], 0)
        library['section_key'] = sections.get(library['name'])

        # Calculate actual percentage for metrics
        expected_media_count = library['media_count']
        actual_file_count = library['file_count']
        actual_percentage = (actual_file_count / expected_media_count * 100) if expected_media_count > 0 else 0

        try:
            protection = LibraryProtection.for_library(config_data, library)
            success = process_library(plex, library, logger, dry_run=dry_run, protection=protection)
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error(f'Error while processing library "{library["name"]}": {e}')
            success = _set_status(library, STATUS_FAILED, str(e))

        if library['status'] == STATUS_DEFERRED:
            logger.warning(f'Library "{library["name"]}" deferred: {library["reason"]}.')
            deferred_libraries.append(library['name'])
        elif success:
            logger.info(f'Library "{library["name"]}" processed successfully.')
            successful_libraries.append(library['name'])
        else:
            logger.error(f'Library "{library["name"]}" processing failed.')
            failed_libraries.append(library['name'])
        statuses[library['name']] = {'status': library['status'], 'reason': library['reason']}
        if not library.get('retry', True):
            statuses[library['name']]['retry'] = False

        # Record metrics if collector is provided
        if metrics_collector:
            metrics_collector.add_library_result(
                name=library['name'],
                success=success,
                file_count=actual_file_count,
                media_count=expected_media_count,
                threshold_percentage=actual_percentage,
                error_message=None if success else library['reason'],
                status=library['status']
            )

    # Report final status. Deferred libraries were skipped safely and are not failures.
    total_libraries = len(all_media_info)
    exit_code = 0

    if failed_libraries:
        logger.error(f'Processing completed with errors. Failed: {len(failed_libraries)}/{total_libraries} libraries: {", ".join(failed_libraries)}')
        if successful_libraries:
            logger.info(f'Successfully processed: {", ".join(successful_libraries)}')
        exit_code = 2 if len(failed_libraries) == total_libraries else 1  # Complete or partial failure
    elif deferred_libraries:
        logger.info(f'{len(successful_libraries)}/{total_libraries} libraries processed successfully; deferred: {", ".join(deferred_libraries)}')
    else:
        logger.info(f'All {total_libraries} libraries processed successfully.')

    # Finalize metrics
    if metrics_collector:
        metrics_collector.end_run(exit_code)
        metrics_collector.save_metrics()
        # Metrics saving is now optional with graceful failure handling

    return exit_code, statuses


def main(config_data: dict, logger: Optional[logging.Logger] = None, metrics_collector: Optional[MetricsCollector] = None) -> int:
    """Main function to validate directories and empty Plex trash.

    Args:
        config_data: Configuration dictionary loaded from config file.
        logger: Logger instance for logging messages. If None, uses root logger.
        metrics_collector: Optional metrics collector for observability.

    Returns:
        Exit code: 0 for success, 1 for partial failures, 2 for complete failure.
    """
    exit_code, _ = run_cleanup(config_data, logger, metrics_collector)
    return exit_code


def _webhook_cleanup(logger: logging.Logger):
    """Build the callback the webhook worker uses to run the pipeline for some libraries.

    The configuration is reloaded for every run, so changes such as turning on
    ``dry_run`` apply to webhook runs right away, just as they do to scheduled runs
    (which start a new process each time). If it cannot be loaded, the run is skipped
    rather than falling back to the configuration the server started with.
    """
    def run(library_names: list[str], run_details: dict) -> dict[str, dict]:
        try:
            config_data = config.get_config()
        except Exception as e:  # noqa: BLE001 - any load failure must skip the run
            reason = f'config.yml could not be reloaded: {e}'
            logger.error(f'Skipping webhook-triggered run: {reason}')
            return {name: {'status': STATUS_FAILED, 'reason': reason, 'retry': False} for name in library_names}
        _, statuses = run_cleanup(config_data, logger, MetricsCollector(), library_names=library_names,
                                  trigger='webhook', run_details=run_details)
        configured = {library['name'] for library in config_data.get('libraries', [])}
        for name in library_names:
            if name not in configured:
                statuses[name] = {'status': STATUS_FAILED, 'reason': 'library is no longer configured', 'retry': False}
        return statuses
    return run


def config_problems(config_data: dict) -> list[str]:
    """Configuration problems that a restart cannot fix, checked before anything runs."""
    return webhook.validate_settings(config_data) + replacement_protection.config_problems(config_data)


def cli_main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point - loads configuration and runs main application.

    Args:
        argv: Command line arguments (default: ``sys.argv[1:]``).
            ``--serve`` runs the long-running webhook server instead of a single run.
            ``--webhook-enabled`` only reports, via the exit code (0 = yes, 1 = no),
            whether the configuration enables the webhook server.
            ``--check-config`` only validates the configuration and environment
            (0 = valid, 1 = invalid, with the problems printed).

    Returns:
        Exit code: 0 for success, 1 for partial failures, 2 for complete failure.
    """
    argv = sys.argv[1:] if argv is None else argv
    # Load configuration
    try:
        config_data = config.get_config()
    except (jsonschema.ValidationError, FileNotFoundError, PermissionError, IsADirectoryError, ValueError) as e:
        print(f'Failed to load configuration: {e}')
        return 1

    if '--webhook-enabled' in argv:
        return 0 if (config_data.get('webhook') or {}).get('enabled') else 1
    if '--check-config' in argv:
        problems = config_problems(config_data)
        for problem in problems:
            print(f'Configuration error: {problem}')
        return 1 if problems else 0

    # Configure logging with optional JSON format and file rotation
    log_level = config_data.get('settings', {}).get('log_level', 'INFO')
    log_format = os.getenv('LOG_FORMAT', 'standard')  # 'standard' or 'json'
    log_file = os.getenv('LOG_FILE')  # Optional file path for rotation
    
    logger = setup_logging(
        log_level=log_level,
        log_format=log_format,
        log_file=log_file
    )
    logger.debug(f'Configuration loaded: {config_data}')

    if '--serve' in argv:
        return webhook.serve(config_data, logger, _webhook_cleanup(logger))

    # Initialize metrics collector
    metrics_collector = MetricsCollector()

    exit_code = main(config_data, logger, metrics_collector)
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(cli_main())
