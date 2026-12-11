import os
import re
import copy
import jpype
import shutil
import logging
import tempfile
import concurrent.futures
import threading
from enum import Enum

from tools import io_utils
from tools.llm_api import LLMCaller
from tools.execute_test import JavaRunner
from tools.time_agent import TimeRecorder
from tools.code_analysis import JavaCodeEditor
from tools.prompt_generator import PromptGenerator


def check_class_name(init_class:str, tcname:str, pcname:str=""):
    class_name = re.findall(r'class ([\w$/\s.]+)(<.*>)?( extends [\w]+)?', init_class)[0][0]
    new_class = copy.copy(init_class)
    if class_name != tcname:
        new_class = new_class.replace(class_name, tcname)
    package_name = re.findall(r'package\s+([\w\.]+);', init_class)[0]
    if len(pcname)>0 and package_name != pcname:
        new_class = new_class.replace(package_name, pcname)
    return new_class


class RuleError(Enum):
    UNRESLOVE_SYMBOL = 1
    UNREPORTED_EXCEPTION = 2
    PRIVATE_ACCESS = 3
    DUPLICATE_INNER_CLASS = 4
    OTHER = 4


class VerifyResult(Enum):
    PASS = "pass"
    COMPILE_ERROR = "compilation"
    EXECUTE_ERROR = "execution"


class CodeRepairer(JavaRunner):
    max_tries: int
    half_tries: int
    url: str
    testclass_path: str
    temp_path: str
    import_dict: dict
    llm_caller: LLMCaller
    prompt_gen: PromptGenerator
    parser: JavaCodeEditor
    class_editor: jpype.JClass

    def __init__(self, dependency_fd, project_url, tc_path:str, fix_tries:int, impt_dict:dict):
        super().__init__(project_url, dependency_fd)
        self.max_tries = fix_tries
        self.half_tries = int((fix_tries)/2)
        self.url = project_url
        self.testclass_path = tc_path
        self.temp_path = f"{self.testclass_path}/temp/"
        self.import_dict = impt_dict
        self.llm_caller = LLMCaller()
        self.prompt_gen = PromptGenerator('./templates', [])
        self.parser = JavaCodeEditor()
        self.class_editor = jpype.JClass("editcode.TestClassUpdator")
        self.logger = logging.getLogger(__name__)

    def compile_and_execute(self, class_path, test_class):
        passrate = -2.0
        cflag, cfeedback = self.compile_test(class_path)
        if not cflag:
            return (VerifyResult.COMPILE_ERROR, cfeedback, passrate)
        eflag, efeedback = self.run_singal_unit_test(test_class, coverage=False)
        passrate = -1.0
        if eflag:
            try:
                cases = int(re.findall(r"([0-9]+) tests started", efeedback)[0])
                passed = int(re.findall(r"([0-9]+) tests successful", efeedback)[0])
                if cases > 0: passrate = passed / cases 
            except:
                pass
        if not eflag or passrate<0.9:
            return (VerifyResult.EXECUTE_ERROR, efeedback, passrate)
        return (VerifyResult.PASS, "", passrate)


    def parse_compile_feedback(self, feedback:str, class_path:str):
        '''
        Parse the compilation feedback to get the error line number and error message.
        '''
        rule_fixes = []
        llm_fixes = []
        split_str = class_path.replace("/", os.sep)
        errors = feedback.split(f"{split_str}:")
        for error in errors:
            if str(error).find(": error: ")==-1: continue
            splits = error.split(": error: ")
            try:
                line = int(splits[0]) - 1
                msg = splits[1]
                if msg.find("cannot find symbol") > -1:
                    rule_fixes.append([line, msg, RuleError.UNRESLOVE_SYMBOL])
                elif msg.find("unreported exception") > -1:
                    rule_fixes.append([line, msg, RuleError.UNREPORTED_EXCEPTION])
                elif msg.startswith("class") and msg.find("is already defined")>-1:
                    rule_fixes.append([line, msg, RuleError.DUPLICATE_INNER_CLASS])
                # elif msg.find("private access")>-1 and msg.find(method_name)>-1:
                #     rule_fixes.append([line, msg, RuleError.PRIVATE_ACCESS])
                llm_fixes.append([line, msg])
            except:
                continue
        return [rule_fixes, llm_fixes]

    def check_timeout_cases(self, test_class:str, code:str):
        feedback = self.run_test_verbose(test_class)
        """
        | | +-- testPrintContent()
        """
        feedback_lines = feedback.splitlines()
        feedback_lines.reverse()
        for line in feedback_lines:
            if line.startswith("| | +-- "):
                method_to_clean = line.replace("| | +-- ", "").split("(")[0]
                self.parser.parse(code)
                start, end, mnames = self.parser.get_test_case_position()
                if method_to_clean in mnames:
                    mindex = mnames.index(method_to_clean)
                    self.parser.remove_lines([start[mindex], end[mindex]])
                    return self.parser.get_code()
        return code

    def repair_by_rules(self, test_class, error_infos):
        '''
        Use the compilation feedback and corresponding test cases as input
        Repair the test cases through rules.
        0. check package name and class name
        1. fix wrong/missing import statements
        2. fix unreported exception
        '''
        self.parser.parse(test_class)
        remove_imports = []
        add_imports = set()
        exception_lines = []
        symbol_pattern = r'symbol:\s+(class|variable) (.*)'
        ster_flag = False
        for line, msg, type in error_infos:
            if type == RuleError.UNRESLOVE_SYMBOL:
                group = re.findall(symbol_pattern, msg)
                if len(group) > 0:
                    symbol = group[0][1]
                    add_import = self.import_dict.get(symbol, [])
                    add_imports.update(add_import)
                if msg.find("import ") > -1:
                    remove_imports.append(line)
            elif type == RuleError.UNREPORTED_EXCEPTION:
                exception_lines.append(line)
            elif type == RuleError.DUPLICATE_INNER_CLASS:
                ster_flag = True
                pass
        if len(exception_lines) > 0:
            self.logger.info(f"add exception declaration in lines {exception_lines}")
            self.parser.add_exception(exception_lines)
        if len(remove_imports) > 0:
            self.logger.info(f"remove imports in lines {remove_imports}")
            self.parser.remove_lines(remove_imports)
        if len(add_imports) > 0:
            self.logger.info(f"add imports {add_imports}")
            self.parser.add_imports(list(add_imports))
        new_class = self.parser.get_code()
        if ster_flag:
            TestClassSterilizer = jpype.JClass("editcode.TestClassSterilizer")
            new_class = str(TestClassSterilizer.main([new_class, "inner_class"]))
        return new_class

    def repair_by_LLM(self, test_class, feedback, prompt_path, response_path, context, repair_type:VerifyResult):
        '''
        Use the compilation/execution feedback and corresponding test cases as input
        Repair the test cases through LLM.
        '''
        context = {
            repair_type.value: True,
            "code_to_fix": test_class,
            "feedback": feedback,
            "context_dict": context
        }
        prompt = self.prompt_gen.generate_single("post", context)
        code, response = self.llm_caller.get_response_code(prompt)
        code = str(self.class_editor.main([test_class, code, "true", response_path]))
        io_utils.write_text(prompt_path, prompt)
        io_utils.write_text(response_path, response)
        # todo: transform to code diff
        return code

    def clean_error_cases(self, error_infos:list, code:str):
        '''
        Clean/Comment the error test cases from the test class.
        '''
        self.parser.parse(code)
        start, end, _ = self.parser.get_test_case_position()
        lines = [line for line, _ in error_infos]
        for line in lines.copy():
            for i in range(0, len(start)):
                if line >=start[i] and line<=end[i]:
                    lines.append([start[i], end[i]])
                    break
        self.logger.info(f"clean error cases in lines {lines}")
        self.parser.comment_code(lines)
        return self.parser.get_code()

    timeout_feedback = "Time takes too long while executing test class"

    @TimeRecorder
    def check_test_class(self, task_info:dict, prompt_path:str, response_path:str, context_path:str):
        '''
        Check if the test class is compileable.
        If not, repair the test cases through rules & LLM.
        '''
        test_path = task_info["test-path"]
        test_class = task_info["test-class"]
        class_name = test_path.split('/')[-1]
        class_path = f"{self.testclass_path}/{class_name}"
        target_path = f"{self.url}/{test_path}"
        passrates = []
        count = 0
        fixed_code = io_utils.load_text(class_path)
        context = io_utils.load_json(context_path)
        io_utils.copy_file(class_path, target_path)

        flag, feedback, passrate = self.compile_and_execute(test_path, test_class)
        passrates.append(passrate)
        while flag!=VerifyResult.PASS and count<self.max_tries:
            temp = f"{self.temp_path}/{class_name}".replace(".java", f"_{count}.java")
            io_utils.write_text(temp, fixed_code)
            self.logger.info(f"try to repair test class {class_path}...")
            if flag == VerifyResult.COMPILE_ERROR:
                error_infos = self.parse_compile_feedback(feedback, test_path)
                fixed_code = self.repair_by_rules(fixed_code, error_infos[0])
                io_utils.write_text(target_path, fixed_code)
                flag, feedback, passrate = self.compile_and_execute(test_path, test_class)
            if flag!=VerifyResult.PASS:
                prompt = f"{prompt_path}_{count}.md"
                response = f"{response_path}_{count}.md"
                if flag == VerifyResult.EXECUTE_ERROR and feedback.find(self.timeout_feedback)>-1:
                    fixed_code = self.check_timeout_cases(test_class, fixed_code)
                    flag, feedback, passrate = self.compile_and_execute(test_path, test_class)
                    if flag == VerifyResult.PASS:
                        count += 1
                        break
                fixed_code = self.repair_by_LLM(fixed_code, feedback, prompt, response, context, flag)
                io_utils.write_text(target_path, fixed_code)
                flag, feedback, passrate = self.compile_and_execute(test_path, test_class)
                if flag == VerifyResult.COMPILE_ERROR and count>=self.half_tries:
                    error_infos = self.parse_compile_feedback(feedback, test_path)
                    commented_code = self.clean_error_cases(error_infos[-1], fixed_code)
                    io_utils.write_text(target_path, commented_code)
                    cflag, cfeedback, cpassrate = self.compile_and_execute(test_path, test_class)
                    if cpassrate > passrate:
                        flag = cflag
                        feedback = cfeedback
                        passrate = cpassrate
                        fixed_code = commented_code
            passrates.append(passrate)
            count += 1

        if count > 0:
            temp = f"{self.temp_path}/{class_name}".replace(".java", f"_{count}.java")
            io_utils.write_text(temp, fixed_code)
            # get the test class with max passrate
            max_value = max(passrates)
            max_index = passrates.index(max_value) if max_value>=0 else len(passrates)-1
            if max_index < count:
                index_file = f"{self.temp_path}/{class_name}".replace(".java", f"_{max_index}.java")
                fixed_code = io_utils.load_text(index_file)
            io_utils.write_text(class_path, fixed_code)
        return


def repair_groups(tasks:list):
    """
    Group the test classes that can be checked at the same time.
    Test classes that share an id, a class name or a file name read and write the same source,
    temporary copies and repair records, so they stay in one group in their original order.
    Names that differ only in letter case are one file on a case-insensitive file system, so they
    count as shared. A task with a missing field is not grouped by it and fails in its own check.
    Returns a list of groups, each a list of (position, task).
    """
    parent = list(range(len(tasks)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first = {}
    for i, ts_info in enumerate(tasks):
        test_path = ts_info.get("test-path")
        file_name = test_path.split("/")[-1] if isinstance(test_path, str) else None
        for kind, value in (("id", ts_info.get("id")), ("class", ts_info.get("test-class")),
                            ("path", test_path), ("file", file_name)):
            if not isinstance(value, str):
                continue
            j = first.setdefault((kind, value.casefold()), i)
            a, b = root(i), root(j)
            parent[max(a, b)] = min(a, b)
    groups = {}
    for i, ts_info in enumerate(tasks):
        groups.setdefault(root(i), []).append((i, ts_info))
    return list(groups.values())


def copy_test_resources(project_path:str, scratch:str):
    """
    Copy the files in target/test-classes that are not class files, such as fixtures that a prepared
    project keeps there, to a folder in scratch that every test class can read while it runs apart.
    Returns the folder relative to the project, or None when target/test-classes does not exist.
    """
    source = f"{project_path}/target/test-classes"
    if not os.path.isdir(source):
        return None
    resources = f"{scratch}/resources"
    def left_out(folder, names):
        # Class files, and links whose target is missing: a test cannot read those either. A link is
        # checked from the folder it is in, which is where a relative link is resolved.
        return [name for name in names
                if name.endswith(".class") or not os.path.exists(os.path.join(folder, name))]

    shutil.copytree(source, f"{project_path}/{resources}", ignore=left_out)
    return resources


def merge_test_classes(project_path:str, scratch:str, positions:int):
    """
    Copy the class files that each test class was compiled to on its own into target/test-classes,
    in the original order of the test classes, then remove scratch. A class file that two test
    classes both produce ends up as the later one's, whatever order the checks ended in.
    When a copy fails the error is raised and scratch is kept, so no class file is lost.
    """
    scratch_path = f"{project_path}/{scratch}"
    try:
        for index in range(positions):
            own_path = f"{scratch_path}/{index}"
            if os.path.isdir(own_path):
                shutil.copytree(own_path, f"{project_path}/target/test-classes", dirs_exist_ok=True)
    except OSError:
        logging.getLogger(__name__).error("Could not copy class files to target/test-classes; they are kept in %s", scratch_path)
        raise
    shutil.rmtree(scratch_path)


def verify_test_classes(file_structure, task_setting, dataset_info):
    '''
    Compile test class to check correctness
    If there are compilation errors, fix the test cases through compilation feedback.
    '''
    root_path = os.getcwd().replace("\\", "/")
    dependency_path = f"{root_path}/{file_structure.DEPENDENCY_PATH}"
    dataset_dir = file_structure.DATASET_PATH
    code_info_path = file_structure.CODE_INFO_PATH
    prompt_path = file_structure.PROMPT_PATH
    fix_path = file_structure.FIX_PATH
    testclass_path = file_structure.TESTCLASSS_PATH
    projects = task_setting.PROJECTS
    case_list = task_setting.CASES_LIST
    fix_tries = task_setting.FIX_TRIES
    project_select = True if len(projects)>0 else False
    case_select = True if len(case_list)>0 else False
    mworker = len(dataset_info)
    logger = logging.getLogger(__name__)
    # Test classes of one project checked at the same time. With the default of one, each class is
    # compiled, run and repaired before the next one starts, in the original order.
    repair_workers = max(1, int(getattr(task_setting, "REPAIR_WORKERS", os.environ.get("KTESTER_REPAIR_WORKERS", 1))))

    def run_project(project_info, project_name):
        project_path = f"{root_path}/{dataset_dir}/{project_info['project-url']}"
        project_prompt = prompt_path.replace("<project>", project_name)
        project_fix = fix_path.replace("<project>", project_name)
        project_testclass = testclass_path.replace("<project>", project_name)
        code_info = io_utils.load_json(f"{code_info_path}/json/{project_name}.json")
        import_dict = code_info["import_dict"]
        # A repairer keeps the class it is editing in its parser, so each thread gets its own.
        local = threading.local()

        def check(index, ts_info):
            # A repairer that cannot be set up is an error of the project, not of one test class.
            if not hasattr(local, "code_repair"):
                local.code_repair = CodeRepairer(dependency_path, project_path, project_testclass, fix_tries, import_dict)
            try:
                tid = ts_info["id"]
                # javac writes one class file for each top-level class in a test file, and the folder
                # of test classes comes before target/classes when a test runs. In a shared folder, a
                # test file that declares a class named like a project class, or like a helper class
                # of another test, changes what the other test classes run against. So each test
                # class is compiled to and run from a folder of its own.
                own_classes = f"{scratch}/{index}"
                os.makedirs(f"{project_path}/{own_classes}")
                local.code_repair.set_test_classes(own_classes, resources)
                context_path = f"{project_prompt}/{tid}/usage_context.json"
                case_prompt_path = f"{project_fix}/{tid}/repair_prompt"
                case_response_path = f"{project_fix}/{tid}/repair_response"
                local.code_repair.check_test_class(ts_info, case_prompt_path, case_response_path, context_path)
            except Exception:
                logger.exception("Skipping test class %s in post process", ts_info.get("test-class", ts_info.get("id")))

        def check_group(group):
            for index, ts_info in group:
                check(index, ts_info)

        tasks = [ts_info for ts_info in project_info["focal-methods"]
                 if not case_select or ts_info["id"] in case_list]
        local.code_repair = CodeRepairer(dependency_path, project_path, project_testclass, fix_tries, import_dict)
        # A folder that only this call uses, so that nothing else under target is touched.
        os.makedirs(f"{project_path}/target", exist_ok=True)
        scratch = "target/" + os.path.basename(tempfile.mkdtemp(prefix="repair-classes-", dir=f"{project_path}/target"))
        try:
            resources = copy_test_resources(project_path, scratch)
        except Exception:
            shutil.rmtree(f"{project_path}/{scratch}", ignore_errors=True)
            raise
        try:
            if repair_workers == 1:
                for index, ts_info in enumerate(tasks):
                    check(index, ts_info)
            else:
                groups = repair_groups(tasks)
                logger.info(f"verify {len(tasks)} test classes in {project_name} with {repair_workers} workers, "
                            f"{len(tasks) - len(groups)} kept behind a test class that uses the same files")
                with concurrent.futures.ThreadPoolExecutor(max_workers=repair_workers) as pool:
                    list(pool.map(check_group, groups))
        finally:
            # Leave the class files in target/test-classes, where later steps expect them.
            merge_test_classes(project_path, scratch, len(tasks))
        return project_path

    with concurrent.futures.ThreadPoolExecutor(max_workers=mworker) as executor:
        futures = []
        for pj_name, pj_info in dataset_info.items():
            if project_select and pj_name not in projects: continue
            logger.info(f"verify process test classes in {pj_name}...")
            futures.append(executor.submit(run_project, pj_info, pj_name))
        for future in concurrent.futures.as_completed(futures):
            try:
                project_path = future.result()
                logger.info(f"Post process completed: {project_path}")
            except Exception as e:
                logger.error(f"Error in post process: {e}")
    return


if __name__ == "__main__":
    import os
    import sys 
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    s = '''
    '''
    # code_repair = CodeRepairer("", "", 1)
    pass
