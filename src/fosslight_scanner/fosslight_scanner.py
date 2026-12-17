#!/usr/bin/env python
# -*- coding: utf-8 -*-
# FOSSLight Scanner
# Copyright (c) 2020 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import inspect
import os
import sys
import re
import logging
import warnings
import shutil
import shlex
import stat
import subprocess
from pathlib import Path

from fosslight_binary import binary_analysis
from fosslight_dependency.run_dependency_scanner import run_dependency_scanner
from fosslight_util.download import cli_download_and_extract, compression_extension
from fosslight_util.download import extract_compressed_file as extract_file
from ._get_input import get_input_mode
from fosslight_util.set_log import init_log, move_log_file
from fosslight_util.timer_thread import TimerThread
import fosslight_util.constant as constant
from fosslight_util.output_format import check_output_formats_v2
from fosslight_util.cover import CoverItem, dump_result_log
from fosslight_util.time import (
    current_timestamp_for_filename,
    current_timestamp_utc,
    format_running_time,
    timestamp_for_filename,
)
from fosslight_util.oss_item import ScannerItem
from fosslight_util.output_format import write_output_file
from fosslight_util.exclude import get_excluded_paths

from .common import (
    call_analysis_api, update_oss_item,
    correct_scanner_result, create_scancodejson
)
from ._run_compare import run_compare

fosslight_source_installed = True
try:
    from fosslight_source.cli import run_scanners as source_analysis
except ModuleNotFoundError:
    fosslight_source_installed = False

OUTPUT_REPORT_PREFIX = "fosslight_report_all_"
COMPARE_OUTPUT_REPORT_PREFIX = "fosslight_compare_"
PKG_NAME = "fosslight_scanner"
ANALYSIS_FAILED_PREFIX = "Analysis failed: "
logger = logging.getLogger(constant.LOGGER_NAME)
warnings.simplefilter(action='ignore', category=FutureWarning)
_output_dir = "fosslight_raw_data"
_log_file = "fosslight_log_all_"
_start_time = ""
_executed_path = ""
SRC_DIR_FROM_LINK_PREFIX = "fosslight_src_dir_"
SCANNER_MODE = [
    "all", "compare", "binary",
    "bin", "src", "source", "dependency", "dep"
]


def _add_write_permission(target):
    # Add the owner write bit to the existing mode. Replacing the mode instead would
    # drop the read and execute bits a directory needs to be listed.
    try:
        os.chmod(target, os.stat(target).st_mode | stat.S_IWRITE)
    except OSError:
        pass


def _retry_with_write_permission(func, path, _exc):
    # shutil.rmtree calls this only for the entries it failed to remove, so the tree is
    # walked once and only those entries are touched. Windows refuses to delete a
    # read-only file (git writes its pack files read-only), and POSIX refuses to remove
    # an entry of a directory without write permission, so add the write bit to both
    # and retry once. A second failure (e.g. [WinError 32]) propagates to the caller.
    _add_write_permission(os.path.dirname(path))
    _add_write_permission(path)
    func(path)


def remove_tree(path):
    """Remove a temporary directory tree. Returns whether it is gone; never raises."""
    if not os.path.exists(path):
        return True
    try:
        # onerror is deprecated since Python 3.12 in favor of onexc.
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_retry_with_write_permission)
        else:
            shutil.rmtree(path, onerror=_retry_with_write_permission)
        return True
    except Exception as ex:
        logger.warning(f"Failed to remove the temporary directory({path}): {ex}")
        return False


def _all_exclude_mode_for_scanner(
        excluded_path_with_default_exclusion,
        excluded_path_without_dot,
        excluded_files,
        cnt_file_except_skipped):
    return (
        list(excluded_path_with_default_exclusion),
        list(excluded_path_without_dot),
        list(excluded_files),
        cnt_file_except_skipped,
    )


def _git_id_for_token(git_id, git_token):
    if git_token and not git_id:
        return "oauth2"
    return git_id


def _dependency_git_kwargs(git_id, git_token):
    git_id = _git_id_for_token(git_id, git_token)
    parameters = inspect.signature(run_dependency_scanner).parameters
    accepts_any = any(item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values())
    if accepts_any or ("git_id" in parameters and "git_token" in parameters):
        return {"git_id": git_id, "git_token": git_token}
    if git_token:
        logger.warning(
            "Installed fosslight_dependency does not accept --id and --git_token. "
            "Dependency analysis continues without Git credentials.")
    return {}


def run_dependency(path_to_analyze, output_file_with_path, params="", path_to_exclude=[], formats=[],
                   recursive_dep=False, all_exclude_mode=(), git_id="", git_token=""):
    success = False
    result = ScannerItem(PKG_NAME, "")

    package_manager = ""
    pip_activate_cmd = ""
    pip_deactivate_cmd = ""
    output_custom_dir = ""
    app_name = ""
    github_token = ""
    runtime_config = ""

    try:
        if params:
            match_obj = re.findall(
                r"\s*(--runtime-config|-[admcnt])\s*(?:'([^']*)'|([^\s-][^\s]*))\s*", params)
            for param, quoted_value, bare_value in match_obj:
                value = quoted_value if quoted_value else bare_value
                if param == "-m":
                    package_manager = value
                elif param == "-a":
                    pip_activate_cmd = value
                elif param == "-d":
                    pip_deactivate_cmd = value
                elif param == "-c":
                    output_custom_dir = value
                elif param == "-n":
                    app_name = value
                elif param == "-t":
                    github_token = value
                elif param == "--runtime-config":
                    runtime_config = value
    except Exception as ex:
        logger.warning(f"Set dependency Param: {ex}")

    timer = TimerThread()
    timer.setDaemon(True)
    timer.start()

    try:
        api_success, scan_result = call_analysis_api(
            path_to_analyze, "Dependency Analysis",
            -1, run_dependency_scanner,
            package_manager,
            os.path.abspath(path_to_analyze),
            output_file_with_path,
            pip_activate_cmd, pip_deactivate_cmd,
            output_custom_dir, app_name,
            github_token, formats, True, path_to_exclude=path_to_exclude,
            graph_path="", graph_size=(600, 600),
            recursive=recursive_dep,
            all_exclude_mode=all_exclude_mode,
            runtime_config=runtime_config,
            **_dependency_git_kwargs(git_id, git_token)
        )
        if api_success and scan_result:
            success, result = scan_result
    except Exception as ex:
        logger.warning(f"Run dependency: {ex}")

    return success, result


def source_analysis_wrapper(*args, **kwargs):
    selected_scanner = kwargs.pop('selected_scanner', 'all')
    source_write_json_file = kwargs.pop('source_write_json_file', False)
    source_print_matched_text = kwargs.pop('source_print_matched_text', False)
    source_time_out = kwargs.pop('source_time_out', 120)
    kb_url = kwargs.pop('kb_url', '')
    kb_token = kwargs.pop('kb_token', '')
    formats = kwargs.pop('formats', [])
    args = list(args)
    args.insert(2, source_write_json_file)
    args.insert(5, source_print_matched_text)
    args.insert(6, formats)

    return source_analysis(*args, selected_scanner=selected_scanner, time_out=source_time_out,
                           kb_url=kb_url, kb_token=kb_token, **kwargs)


def run_scanner(src_path, dep_arguments, output_path, keep_raw_data=False,
                run_src=True, run_bin=True, run_dep=True,
                remove_src_data=True, result_log={}, output_files=[],
                output_extensions=[], num_cores=-1,
                default_oss_name="", default_oss_version="", url="",
                correct_mode=True, correct_fpath="", ui_mode=False, path_to_exclude=[],
                selected_source_scanner="all", source_write_json_file=False, source_print_matched_text=False,
                source_time_out=120, kb_url="", kb_token="", binary_simple=False, formats=[],
                recursive_dep=False, no_merge=False, report_results=None,
                git_id="", git_token=""):

    global _start_time

    final_excel_dir = output_path
    final_reports = []
    success = True
    all_cover_items = []
    requested_analyses = [name for name, requested in (("Source", run_src), ("Binary", run_bin), ("Dependency", run_dep))
                          if requested]
    succeeded_analyses = set()

    if not remove_src_data:
        success, final_excel_dir, result_log = init(output_path)
    elif not _start_time:
        _start_time = current_timestamp_utc()

    all_scan_item = ScannerItem(PKG_NAME, _start_time)
    _file_time = timestamp_for_filename(_start_time)
    _json_ext = '.json'

    if not output_files:
        # If -o does not contains file name, set default name
        while len(output_files) < len(output_extensions):
            output_files.append(None)
        for i, output_extension in enumerate(output_extensions):
            if output_files[i] is None or output_files[i] == "":
                if formats:
                    if formats[i].startswith('spdx'):
                        output_files[i] = f"fosslight_spdx_all_{_file_time}"
                    elif formats[i].startswith('cyclonedx'):
                        output_files[i] = f'fosslight_cyclonedx_all_{_file_time}'
                    else:
                        if output_extension == _json_ext:
                            output_files[i] = f"fosslight_opossum_all_{_file_time}"
                        else:
                            output_files[i] = f"fosslight_report_all_{_file_time}"
                else:
                    if output_extension == _json_ext:
                        output_files[i] = f"fosslight_opossum_all_{_file_time}"
                    else:
                        output_files[i] = f"fosslight_report_all_{_file_time}"
    if not correct_fpath:
        correct_fpath = src_path

    excluded_path_with_default_exclusion, excluded_path_without_dot, excluded_files, cnt_file_except_skipped = (
            get_excluded_paths(src_path, path_to_exclude))
    logger.debug(f"Skipped paths: {excluded_path_with_default_exclusion}")

    try:
        final_excel_dir = os.path.abspath(final_excel_dir)
        abs_path = os.path.abspath(src_path)
        _default_ext = '.xlsx'
        _default_format = 'excel'
        if success:
            if run_src:
                try:
                    if fosslight_source_installed:
                        source_formats = [_default_format]
                        if any(output_format.startswith('spdx') for output_format in formats):
                            source_formats.append('spdx-json')
                        src_output = os.path.join(_output_dir, f"fosslight_report_src_{_file_time}{_default_ext}")
                        success, result = call_analysis_api(
                                    src_path,
                                    "Source Analysis",
                                    -1, source_analysis_wrapper,
                                    abs_path,
                                    src_output,
                                    num_cores,
                                    True,
                                    path_to_exclude=path_to_exclude,
                                    selected_scanner=selected_source_scanner,
                                    source_write_json_file=source_write_json_file,
                                    source_print_matched_text=source_print_matched_text,
                                    source_time_out=source_time_out,
                                    kb_url=kb_url,
                                    kb_token=kb_token,
                                    formats=source_formats,
                                    merge_by_folder=not no_merge,
                                    all_exclude_mode=_all_exclude_mode_for_scanner(
                                        excluded_path_with_default_exclusion,
                                        excluded_path_without_dot,
                                        excluded_files,
                                        cnt_file_except_skipped)
                        )
                        if success and result[2]:
                            all_scan_item.file_items.update(result[2].file_items)
                            all_cover_items.append(result[2].cover)
                        if success and result[0]:
                            succeeded_analyses.add("Source")

                    else:  # Run fosslight_source by using docker image
                        output_rel_path = os.path.relpath(abs_path, os.getcwd())
                        command = shlex.quote(f"docker run -it -v {_output_dir}:/app/output "
                                              f"fosslight -p {output_rel_path} -o output")
                        if path_to_exclude:
                            command += f" -e {' '.join(path_to_exclude)}"
                        if kb_url:
                            command += f" --kb_url {shlex.quote(kb_url)}"
                        if kb_token:
                            command += f" --kb_token {shlex.quote(kb_token)}"
                        if no_merge:
                            command += " --no_merge"
                        command_result = subprocess.run(command, stdout=subprocess.PIPE, text=True)
                        logger.info(f"Source Analysis Result:{command_result.stdout}")
                        if command_result.returncode == 0:
                            succeeded_analyses.add("Source")

                except Exception as ex:
                    logger.warning(f"Failed to run source analysis: {ex}")

            if run_bin:
                bin_output = os.path.join(_output_dir, f"fosslight_report_bin_{_file_time}{_default_ext}")
                success, result = call_analysis_api(src_path, "Binary Analysis",
                                                    -1, binary_analysis.find_binaries,
                                                    abs_path,
                                                    bin_output,
                                                    [_default_format], kb_url, kb_token, binary_simple,
                                                    correct_mode, correct_fpath,
                                                    path_to_exclude=path_to_exclude,
                                                    all_exclude_mode=_all_exclude_mode_for_scanner(
                                                        excluded_path_with_default_exclusion,
                                                        excluded_path_without_dot,
                                                        excluded_files,
                                                        cnt_file_except_skipped))
                if success:
                    all_scan_item.file_items.update(result[1].file_items)
                    all_cover_items.append(result[1].cover)
                    if result[0]:
                        succeeded_analyses.add("Binary")

            if run_dep:
                dep_output = os.path.join(_output_dir, f"fosslight_report_dep_{_file_time}{_default_ext}")
                dep_success, dep_scanitem = run_dependency(src_path, dep_output,
                                                           dep_arguments, path_to_exclude, [_default_format],
                                                           recursive_dep,
                                                           all_exclude_mode=_all_exclude_mode_for_scanner(
                                                               excluded_path_with_default_exclusion,
                                                               excluded_path_without_dot,
                                                               excluded_files,
                                                               cnt_file_except_skipped),
                                                           git_id=git_id, git_token=git_token)
                # An empty item means the dependency scanner crashed before returning a result.
                if dep_scanitem.file_items:
                    all_scan_item.file_items.update(dep_scanitem.file_items)
                    all_cover_items.append(dep_scanitem.cover)
                if dep_success:
                    succeeded_analyses.add("Dependency")
        else:
            return [], requested_analyses

    except Exception as ex:
        logger.error(f"Scanning: {ex}")

    failed_analyses = [name for name in requested_analyses if name not in succeeded_analyses]
    if failed_analyses:
        logger.error(f"{ANALYSIS_FAILED_PREFIX}{', '.join(failed_analyses)}")

    try:
        finish_time = current_timestamp_utc()
        cover = CoverItem(tool_name=PKG_NAME,
                          start_time=_start_time,
                          finish_time=finish_time,
                          input_path=abs_path,
                          exclude_path=excluded_path_without_dot,
                          simple_mode=False)
        cover.comment = cover.create_merged_comment(all_cover_items)
        all_scan_item.cover = cover

        if correct_mode:
            all_scan_item = correct_scanner_result(all_scan_item)

        if remove_src_data:
            all_scan_item = update_oss_item(all_scan_item, default_oss_name, default_oss_version, url)

        combined_paths_and_files = [os.path.join(final_excel_dir, file) for file in output_files]
        report_paths = [os.path.normcase(os.path.abspath(path + extension))
                        for path, extension in zip(combined_paths_and_files, output_extensions)]
        for index, path in enumerate(report_paths):
            if report_paths.count(path) > 1:
                combined_paths_and_files[index] += f"_{formats[index]}"
        report_paths = [os.path.normcase(os.path.abspath(path + extension))
                        for path, extension in zip(combined_paths_and_files, output_extensions)]
        if len(report_paths) != len(set(report_paths)):
            raise ValueError("Requested report output paths must be distinct.")

        ui_mode_report = ""
        if ui_mode:
            output_file = output_files[0] if output_files else OUTPUT_REPORT_PREFIX + _file_time
            output_file_without_ext = os.path.join(final_excel_dir, output_file)
            ui_mode_report = f"{output_file_without_ext}.json"
            if os.path.normcase(os.path.abspath(ui_mode_report)) in report_paths:
                ui_mode_report = f"{output_file_without_ext}_ui.json"
            if os.path.normcase(os.path.abspath(ui_mode_report)) in report_paths:
                raise ValueError("UI report output path conflicts with a requested report.")

        results = [] if report_results is None else report_results
        final_reports = []
        for combined_path_and_file, output_extension, output_format in zip(combined_paths_and_files, output_extensions, formats):
            results.append(write_output_file(combined_path_and_file, output_extension, all_scan_item, {}, {}, output_format,
                                             scanner_covers=[cover, *all_cover_items]))
        for success, msg, result_file in results:
            if success:
                final_reports.append(result_file)
            else:
                logger.error(f"Fail to generate result file {result_file}. msg:({msg})")

        if ui_mode:
            success, err_msg = create_scancodejson(all_scan_item, ui_mode_report, src_path)
            if success and os.path.isfile(ui_mode_report):
                final_reports.append(ui_mode_report)
            else:
                logger.error(f'Fail to generate a ui mode result file({ui_mode_report}): {err_msg}')

        if _start_time:
            result_log["Running time"] = format_running_time(_start_time, finish_time)
        logger.info(dump_result_log(result_log))
    except Exception as ex:
        logger.warning(f"Error to write final report: {ex}")

    try:
        if remove_src_data:
            logger.debug(f"Remove temporary source: {src_path}")
            shutil.rmtree(src_path)
    except Exception as ex:
        logger.debug(f"Error to remove temp files:{ex}")
    return final_reports, failed_analyses


def download_source(link, out_dir, git_id="", git_token=""):
    start_time = current_timestamp_utc()
    success = False
    temp_src_dir = ""
    oss_name = ""
    oss_version = ""
    try:
        success, final_excel_dir, result_log = init(out_dir)
        temp_src_dir = os.path.join(
            _output_dir, SRC_DIR_FROM_LINK_PREFIX + timestamp_for_filename(start_time))

        link = link.strip()
        logger.info(f"Link to download: {link}")
        git_id = _git_id_for_token(git_id, git_token)
        success, msg, oss_name, oss_version, _ = cli_download_and_extract(
            link, temp_src_dir, _output_dir,
            id=git_id, git_token=git_token)

        if success:
            logger.info(f"Downloaded Dir: {temp_src_dir}")
        else:
            temp_src_dir = ""
            logger.error(f"Download failed: {msg}")
    except Exception as ex:
        success = False
        logger.error(f"Failed to analyze from link: {ex}")
    return success, temp_src_dir, oss_name, oss_version


def init(output_path="", make_outdir=True):
    global _output_dir, _start_time, logger

    result_log = {}
    output_root_dir = ""
    _start_time = current_timestamp_utc()
    file_time = timestamp_for_filename(_start_time)

    if output_path != "":
        _output_dir = os.path.join(output_path, _output_dir)
        output_root_dir = output_path
    else:
        output_root_dir = _executed_path

    if make_outdir:
        Path(_output_dir).mkdir(parents=True, exist_ok=True)
        _output_dir = os.path.abspath(_output_dir)

    log_dir = os.path.join(output_root_dir, "fosslight_log")
    logger, result_log = init_log(os.path.join(log_dir, f"{_log_file}{file_time}.txt"),
                                  True, logging.INFO, logging.DEBUG, PKG_NAME)

    logger.info(f"Tool Info : {result_log['Tool Info']}")

    return os.path.isdir(_output_dir), output_root_dir, result_log


def run_main(mode_list, path_arg, dep_arguments, output_file_or_dir, file_format, url_to_analyze,
             hide_progressbar=False, keep_raw_data=False, num_cores=-1,
             correct_mode=True, correct_fpath="", ui_mode=False, path_to_exclude=[],
             selected_source_scanner="all", source_write_json_file=False, source_print_matched_text=False,
             source_time_out=120, kb_url="", kb_token="", binary_simple=False,
             recursive_dep=False, no_merge=False, git_id="", git_token=""):
    global _executed_path

    output_files = []
    default_oss_name = ""
    default_oss_version = ""
    src_path = ""
    _executed_path = os.getcwd()
    extract_folder = ""
    analysis_success = True

    mode_not_supported = list(set(mode_list).difference(SCANNER_MODE))
    if mode_not_supported:
        logger.error(f"[Error]: An unsupported mode was entered.:{mode_not_supported}")
        sys.exit(1)
    if "compare" in mode_list and len(mode_list) > 1:
        logger.error("[Error]: Compare mode cannot be run together with other modes.")
        sys.exit(1)

    if "compare" in mode_list:
        CUSTOMIZED_FORMAT = {'excel': '.xlsx', 'html': '.html', 'json': '.json', 'yaml': '.yaml'}
        if isinstance(path_arg, list) and len(path_arg) == 2:
            before_comp_f = path_arg[0]
            after_comp_f = path_arg[1]
        else:
            logger.error("(compare mode) Enter two FOSSLight report file with 'p' option.")
            return False
    else:
        CUSTOMIZED_FORMAT = {}
        if isinstance(path_arg, list):
            if len(path_arg) == 1:
                src_path = path_arg[0]

                for ext in compression_extension:
                    if src_path.endswith(ext):
                        temp_folder = f"temp_extract_{current_timestamp_for_filename()}"
                        Path(temp_folder).mkdir(parents=True, exist_ok=True)

                        extract_success = extract_file(src_path, temp_folder, False)
                        if extract_success:
                            src_path = os.path.join(_executed_path, temp_folder)
                            extract_folder = src_path
                        break
            else:
                logger.warning(f"(-p option) Cannot analyze with multiple path: {path_arg}")

    success, msg, output_path, output_files, output_extensions, formats = check_output_formats_v2(output_file_or_dir, file_format,
                                                                                                  CUSTOMIZED_FORMAT)
    if output_path == "":
        output_path = _executed_path
    else:
        output_path = os.path.abspath(output_path)

    final_dir = output_path
    output_path = os.path.join(os.path.dirname(output_path), f".fosslight_temp_{current_timestamp_for_filename()}")
    final_reports = []
    if not success:
        logger.error(msg)
        sys.exit(1)
    try:
        if "compare" in mode_list:
            if before_comp_f == '' or after_comp_f == '':
                logger.error("(compare mode) before and after files are necessary.")
                return False
            if not os.path.exists(os.path.join(_executed_path, before_comp_f)):
                logger.error("(compare mode) Cannot find before FOSSLight report file (1st param with -y option).")
                return False
            if not os.path.exists(os.path.join(_executed_path, after_comp_f)):
                logger.error("(compare mode) Cannot find after FOSSLight report file (2nd param with -y option).")
                return False
            ret, final_excel_dir, result_log = init(output_path)
            if not output_files:
                output_files = [COMPARE_OUTPUT_REPORT_PREFIX + timestamp_for_filename(_start_time)]
            compared_outputs = run_compare(
                os.path.join(_executed_path, before_comp_f), os.path.join(_executed_path, after_comp_f),
                final_excel_dir, output_files, output_extensions, _start_time, _output_dir)
            if isinstance(compared_outputs, list):
                final_reports = compared_outputs
        else:
            run_src = False
            run_bin = False
            run_dep = False
            remove_downloaded_source = False

            if "all" in mode_list or (not mode_list):
                run_src = True
                run_bin = True
                run_dep = True
            else:
                if "binary" in mode_list or "bin" in mode_list:
                    run_bin = True
                if "source" in mode_list or "src" in mode_list:
                    run_src = True
                if "dependency" in mode_list or "dep" in mode_list:
                    run_dep = True

            if run_dep or run_src or run_bin:
                if src_path == "" and url_to_analyze == "":
                    src_path, dep_arguments, url_to_analyze = get_input_mode(
                        _executed_path, mode_list, dep_arguments)

                if not hide_progressbar:
                    timer = TimerThread()
                    timer.setDaemon(True)
                    timer.start()

                if url_to_analyze != "":
                    remove_downloaded_source = True
                    analysis_success, src_path, default_oss_name, default_oss_version = download_source(
                        url_to_analyze, output_path, git_id=git_id, git_token=git_token)
                    if not analysis_success:
                        logger.error("Stop the analysis because the source could not be downloaded.")

                if src_path != "":
                    report_results = []
                    final_reports, failed_analyses = run_scanner(
                        src_path, dep_arguments, output_path, keep_raw_data,
                        run_src, run_bin, run_dep, remove_downloaded_source, {}, output_files,
                        output_extensions, num_cores,
                        default_oss_name, default_oss_version, url_to_analyze,
                        correct_mode, correct_fpath, ui_mode, path_to_exclude,
                        selected_source_scanner, source_write_json_file, source_print_matched_text,
                        source_time_out, kb_url,
                        kb_token, binary_simple, formats, recursive_dep, no_merge, report_results=report_results,
                        git_id=git_id, git_token=git_token)
                    if failed_analyses:
                        analysis_success = False
                    if len(report_results) != len(formats) or not all(result[0] for result in report_results):
                        analysis_success = False
                        logger.error("Failed to generate one or more requested reports.")

                if extract_folder:
                    remove_tree(extract_folder)
            else:
                logger.error("(mode) No mode has been selected for analysis.")
        try:
            try:
                log_file_path = os.path.join(output_path, "fosslight_log",
                                             f"{_log_file}{timestamp_for_filename(_start_time)}.txt")
                final_log_dir = os.path.join(final_dir, "fosslight_log")
                os.makedirs(final_log_dir, exist_ok=True)
                final_log_path = os.path.join(final_log_dir, f"{_log_file}{timestamp_for_filename(_start_time)}.txt")
                move_log_file(log_file_path, final_log_path)
            except Exception as ex:
                logger.debug(f"Failed to move log file: {ex}")

            if os.path.exists(output_path):
                os.makedirs(final_dir, exist_ok=True)
                # Deliver the results before removing anything, so that a cleanup failure
                # can never keep them out of the output directory. The raw data lives in
                # output_path, so unless it is kept it is removed along with it below.
                raw_data_name = os.path.basename(os.path.normpath(_output_dir))
                move_failed = False
                moved_sources = set()
                for item in os.listdir(output_path):
                    if not keep_raw_data and item == raw_data_name:
                        continue
                    src_item = os.path.join(output_path, item)
                    dst_item = os.path.join(final_dir, item)
                    try:
                        if os.path.isdir(src_item) and os.path.exists(dst_item):
                            for sub_item in os.listdir(src_item):
                                src_sub_item = os.path.join(src_item, sub_item)
                                shutil.move(src_sub_item, os.path.join(dst_item, sub_item))
                                moved_sources.add(src_sub_item)
                        else:
                            shutil.move(src_item, dst_item)
                            moved_sources.add(src_item)
                    except Exception as ex:
                        # One item that cannot be moved (e.g. a file still held open,
                        # [WinError 32]) must not stop the others from being delivered.
                        move_failed = True
                        logger.warning(f"Failed to move {src_item} to {final_dir}: {ex}")
                if move_failed:
                    # Removing output_path now would delete the results that could not
                    # be moved out of it. Leave it and tell the user where it is.
                    logger.warning(f"Some results could not be moved and are left in {output_path}.")
                else:
                    logger.debug(f"Remove temporary files: {output_path}")
                    remove_tree(output_path)
                if final_reports:
                    # Rewrite only the reports that really arrived in final_dir, so that a
                    # report left behind is reported where it actually is.
                    moved_reports = []
                    for report in final_reports:
                        moved = report.replace(output_path, final_dir)
                        moved_reports.append(moved if report in moved_sources else report)
                    final_reports = moved_reports
                    logger.info(f'Output File: {", ".join(final_reports)}')
        except Exception as ex:
            logger.debug(f"Error to remove temp files:{ex}")
    except Exception as ex:
        logger.warning(str(ex))
        return False
    return analysis_success
