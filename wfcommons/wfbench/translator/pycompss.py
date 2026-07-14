#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# Copyright (c) 2022-2024 The WfCommons Team.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import pathlib
import ast
from logging import Logger
from typing import Optional, Union
import copy
from .abstract_translator import Translator
from ...common import Workflow

this_dir = pathlib.Path(__file__).resolve().parent


class PyCompssTranslator(Translator):
    """
    A WfFormat parser for creating PyCOMPSs workflow applications.

    :param workflow: Workflow benchmark object or path to the workflow benchmark JSON instance.
    :type workflow: Union[Workflow, pathlib.Path],
    :param logger: The logger where to log information/warning or errors (optional).
    :type logger: Logger
    :param manifest_min_inputs: Tasks with at least this many input files read their
        input list from a generated JSON manifest file (via a ``build_manifest`` task)
        instead of receiving every input as an individual command-line argument. This
        avoids extremely long ``--input-files`` command lines (and command-line length
        limits) for high fan-in "join" tasks. Set to a very large number to disable.
    :type manifest_min_inputs: int
    """
    def __init__(self,
                 workflow: Union[Workflow, pathlib.Path],
                 logger: Optional[Logger] = None,
                 manifest_min_inputs: int = 10) -> None:
        """Create an object of the translator."""
        super().__init__(workflow, logger)
        self.parsed_tasks = []
        self.task_counter = 1
        self.output_files_map = {}
        self.output_folder = pathlib.Path("")
        # Minimum number of input files that triggers the JSON-manifest approach.
        self.manifest_min_inputs = manifest_min_inputs
        # Whether the generated workflow needs the build_manifest helper task.
        self.needs_manifest_helper = False

    def translate(self, output_folder: pathlib.Path) -> None:
        """
        Translate a workflow benchmark description (WfFormat) into an actual workflow application.

        :param output_folder: The path to the folder in which the workflow benchmark will be generated.
        :type output_folder: pathlib.Path
        """
        self.output_folder = output_folder
        self.script = ""

        # PyCOMPSs translator
        self.script += "\n# workflow tasks\n"
        self._pycompss_code()

        # Generates pycompss workflow file: template + script
        with open(this_dir.joinpath("templates/pycompss_template.py")) as fp:
            run_workflow_code = fp.read()
        run_workflow_code = run_workflow_code.replace("# Generated code goes here", self.script)
        # write benchmark files
        output_folder.mkdir(parents=True)
        with open(output_folder.joinpath("pycompss_workflow.py"), "w") as fp:
            fp.write(run_workflow_code)
        # additional files
        self._copy_binary_files(output_folder)
        self._generate_input_files(output_folder)

    def _manifest_name(self, task) -> str:
        """Return the (logical) JSON manifest file name for a given task.

        The ``.json`` suffix is required: wfbench only reads the input list from a
        file when the ``--input-files`` value ends in ``.json`` (otherwise it treats
        the value as an inline JSON array).
        """
        return f"{task.task_id}_inputs.json"

    def _build_manifest_task_code(self) -> str:
        """Return the source code of the build_manifest helper task.

        The helper is a *Python* task that writes the list of input file names to a
        JSON file (FILE_OUT). It is given the *logical* file names (basenames), which
        is exactly how COMPSs symlinks a binary task's FILE_IN parameters into its
        sandbox; wfbench then runs with the sandbox as its working directory and
        resolves those names correctly.

        The consuming task still declares every real input as a FILE_IN (so COMPSs
        stages/symlinks them into the sandbox); the manifest only replaces the long
        ``--input-files`` command line, it does not replace the data dependencies.

        NOTE: being a Python task, the workers must be able to import this module
        (pass ``--pythonpath=<dir containing pycompss_workflow.py>`` to runcompss /
        enqueue_compss); binary-only workflows do not need that.
        """
        return (
            "# Helper task: writes the input file list to a JSON manifest so high\n"
            "# fan-in tasks read their inputs from a file instead of from a huge\n"
            "# command line. 'names' are the logical file names, which is how COMPSs\n"
            "# symlinks the inputs into the task sandbox (wfbench runs with the\n"
            "# sandbox as its working dir, so it resolves those names correctly).\n"
            "# NOTE: being a Python task it must be importable on the workers\n"
            "# (runcompss/enqueue_compss --pythonpath=<dir containing this file>).\n"
            "@task(manifest=FILE_OUT)\n"
            "def build_manifest(names, manifest):\n"
            "\timport json\n"
            "\twith open(manifest, 'w') as fp:\n"
            "\t\tjson.dump(names, fp)\n\n\n"
        )

    def _pycompss_code(self) -> None:
        # Determine whether any task needs the JSON-manifest approach, and if so
        # emit the shared build_manifest helper task once, before the other tasks.
        self.needs_manifest_helper = any(
            len(task.input_files) > 1 and len(task.input_files) >= self.manifest_min_inputs
            for task in self.tasks.values()
        )
        if self.needs_manifest_helper:
            self.script += self._build_manifest_task_code()

        # GENERATES PYCOMPSS TASKS (functions)
        bin_path = "${WFBENCH_BIN}"
        data_folder = "os.getenv('WFBENCH_DATA')"
        all_pycompss_tasks_as_functions = {}
        task_number = 1
        for task in self.tasks.values():
            function_name = f"{task.name}{task_number}"
            task_number += 1
            is_root_task = True if task.task_id in self.root_task_names else False
            # Tasks with several inputs read their input list from a JSON manifest
            # file instead of receiving every input as its own parameter/argument.
            use_manifest = (len(task.input_files) > 1
                            and len(task.input_files) >= self.manifest_min_inputs)
            all_input_files_name = []
            task_parameter_names_file_in = ""
            function_parameter_names_file_in = ""
            function_parameters_in = ""
            task_parameter_names_file_out = ""
            function_parameter_names_file_out = ""
            function_parameters_out = ""

            for i in range(len(task.input_files)):
                all_input_files_name.append(task.input_files[i].file_id)
                if len(task.input_files) == 1:
                    task_parameter_names_file_in += f"file_in_{i}=FILE_IN"
                    function_parameter_names_file_in += f"file_in_{i}"
                    if is_root_task:
                        function_parameters_in += "f\"{" + data_folder + "}" + f"/{task.input_files[i].file_id}" + "\""
                    else:
                        function_parameters_in += f"\'{task.input_files[i].file_id}\'"
                else:
                    if i == 0:
                        task_parameter_names_file_in += f"file_in_{i}=FILE_IN"
                        function_parameter_names_file_in += f"file_in_{i}"
                        if is_root_task:
                            function_parameters_in += "f\"{" + data_folder + "}" + f"/{task.input_files[i].file_id}" + "\""
                        else:
                            function_parameters_in += f"\'{task.input_files[i].file_id}\'"
                    else:
                        task_parameter_names_file_in += f", file_in_{i}=FILE_IN"
                        function_parameter_names_file_in += f", file_in_{i}"
                        if is_root_task:
                            function_parameters_in += ", f\"{" + data_folder + "}" + f"/{task.input_files[i].file_id}" + "\""
                        else:
                            function_parameters_in += f", \'{task.input_files[i].file_id}\'"

            # Keep the full list of input references (all real inputs stay declared
            # as FILE_IN so COMPSs stages/symlinks them into the task sandbox). When
            # using the manifest approach we ADD one extra FILE_IN for the manifest
            # file itself; only the wfbench --input-files argument is shortened.
            function_parameters_in_all = function_parameters_in
            manifest_param = ""
            manifest_names_literal = ""
            if use_manifest:
                num_inputs = len(task.input_files)
                manifest_param = f"file_in_{num_inputs}"
                task_parameter_names_file_in += f", {manifest_param}=FILE_IN"
                function_parameter_names_file_in += f", {manifest_param}"
                # Bare logical names == the sandbox symlink names wfbench must open.
                manifest_names_literal = "[" + ", ".join(
                    f"\'{f.file_id}\'" for f in task.input_files) + "]"

            for i in range(len(task.output_files)):
                if len(task.output_files) == 1:
                    task_parameter_names_file_out += f"file_out_{i}=FILE_OUT"
                    function_parameter_names_file_out += f"file_out_{i}"
                    function_parameters_out += f"\'{task.output_files[i].file_id}\'"
                else:
                    if i == 0:
                        task_parameter_names_file_out += f"file_out_{i}=FILE_OUT"
                        function_parameter_names_file_out += f"file_out_{i}"
                        function_parameters_out += f"\'{task.output_files[i].file_id}\'"
                    else:
                        task_parameter_names_file_out += f", file_out_{i}=FILE_OUT"
                        function_parameter_names_file_out += f", file_out_{i}"
                        function_parameters_out += f", \'{task.output_files[i].file_id}\'"
            ############################
            # STORE FUNCTION CALL
            ############################
            if use_manifest:
                # First build the manifest (list of logical input names), then call
                # the task passing all real inputs (for staging) + the manifest file.
                manifest_name = self._manifest_name(task)
                manifest_task_params = function_parameters_in_all
                manifest_task_params += ", " if len(function_parameters_in_all) > 0 else ""
                manifest_task_params += f"\'{manifest_name}\'"
                if len(function_parameters_out) > 0:
                    manifest_task_params += f", {function_parameters_out}"
                build_manifest_call = f"build_manifest({manifest_names_literal}, \'{manifest_name}\')"
                all_pycompss_tasks_as_functions[task.task_id] = (
                    f"{build_manifest_call}\n\t{function_name}({manifest_task_params})"
                )
            else:
                function_parameters_in_out = ""
                function_parameters_in_out += function_parameters_in
                function_parameters_in_out += ", " if len(function_parameters_in) > 0 else ""
                function_parameters_in_out += function_parameters_out
                all_pycompss_tasks_as_functions[task.task_id] = f"{function_name}({function_parameters_in_out})"
            ############################
            # create function decorator: @binary parameters
            ############################
            self.script += f"@binary(binary='{bin_path}/{task.program}'"
            if len(task.args) > 0:
                all_task_args = ""
                for task_arg in task.args:
                    if task_arg.startswith("--output-files"):
                        all_out_params = function_parameter_names_file_out.replace(' ', '').split(',')
                        i = 0
                        all_task_args += "--output-files "
                        all_task_args += "{"
                        if task_arg.find('"{') != -1:
                            task_arg = task_arg.replace('"{', '{')
                            task_arg = task_arg.replace('}"', '}')
                        if task_arg.find('\\\"') != -1:
                            task_arg = task_arg.replace('\\\"', '"')
                        for file_out_name, file_out_size in ast.literal_eval(task_arg.split('--output-files ')[1]).items():
                            if i == 0:
                                all_task_args += "\\\\\\\"" + "{{"+ all_out_params[i] +"}}" + "\\\\\\\":" + str(file_out_size)
                            else:
                                all_task_args += ", \\\\\\\"" + "{{" + all_out_params[i] + "}}" + "\\\\\\\":" + str(file_out_size)
                            i += 1
                        all_task_args += "} "
                    elif task_arg.startswith("--input-files"):
                        if use_manifest:
                            # wfbench reads the input list from the manifest file
                            # (detected by its .json extension) instead of from a
                            # long inline JSON array. The manifest is the extra,
                            # last FILE_IN parameter (file_in_<num_inputs>).
                            all_task_args += "--input-files {{" + manifest_param + "}} "
                        else:
                            all_task_args += "--input-files "
                            all_task_args += "\\\'["
                            i = 0
                            for input_param in function_parameter_names_file_in.replace(' ', '').split(','):
                                if i == 0:
                                    all_task_args += "\\\\\\\"" + "{{"+ input_param +"}}" + "\\\\\\\""
                                else:
                                    all_task_args += ", \\\\\\\"" + "{{" + input_param + "}}" + "\\\\\\\""
                                i += 1
                            all_task_args += "]\\\' "
                    else:
                        all_task_args += f"{task_arg} "
                self.script += f", args='{all_task_args}'"
            self.script += f")\n"


            ############################
            # CREATE FUNCTION DECORATOR: @task parameters
            ############################
            self.script += f"@task"
            self.script += "("
            self.script += task_parameter_names_file_in
            self.script += ", " if len(task_parameter_names_file_in) > 0 else ""
            self.script += task_parameter_names_file_out
            self.script += ")\n"
            ############################
            # CREATE FUNCTION DEFINITION: function parameters
            ############################
            self.script += f"def {function_name}"
            self.script += "("
            self.script += function_parameter_names_file_in
            self.script += ", " if len(function_parameter_names_file_in) > 0 else ""
            self.script += function_parameter_names_file_out
            self.script += "):\n"
            ############################
            # CREATE FUNCTION BODY
            ############################
            self.script += f"\tpass\n\n"



        # INVOKE PYCOMPSS TASKS (functions)
        self.script += f"\n\ndef main_program():\n"
        added_tasks = []
        copy_of_task_parents = copy.deepcopy(self.task_parents)
        # call root tasks first (no parents)
        for task_id, my_parents in copy_of_task_parents.items():
            if len(my_parents) == 0:
                self.script += f"\t{all_pycompss_tasks_as_functions.pop(task_id)}\n"
                added_tasks.append(task_id)
        # remove added tasks from dict
        for task_id in added_tasks:
            copy_of_task_parents.pop(task_id) if task_id in copy_of_task_parents else None

        # call tasks with parents
        while len(all_pycompss_tasks_as_functions) > 0:
            for task_id, my_parents in copy_of_task_parents.items():
                is_ready = False
                for parent in my_parents:
                    if parent not in added_tasks:
                        is_ready = False
                        break
                    else:
                        is_ready = True
                if is_ready:
                    self.script += f"\t{all_pycompss_tasks_as_functions.pop(task_id)}\n"
                    added_tasks.append(task_id)
            # remove added tasks from dict
            for task_id in added_tasks:
                copy_of_task_parents.pop(task_id) if task_id in copy_of_task_parents else None

        # CALL TO MAIN METHOD
        self.script += f"\n\nif __name__ == \"__main__\":\n"
        # START Flowcept
        if self.workflow.workflow_id is not None:
            flowcept_init_code = self._flowcept_init_python(self.workflow.workflow_id, self.workflow.name)
            self.script += "".join("\t" + line + "\n" for line in flowcept_init_code.splitlines())
        # main
        self.script += f"\tmain_program()\n"
        # STOP Flowcept
        if self.workflow.workflow_id is not None:
            self.script += f"\t{self._flowcept_stop_python()}\n"
