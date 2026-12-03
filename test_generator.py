import os
from llm import complete, strip_fences
from fsutil import match_owner


def get_tests_dir(filepath: str) -> str:
    """
    Returns the generated_tests directory for this file.
    Tests live INSIDE the repo directory, not in a global folder.
    e.g. /app/repo2/utils.py → /app/repo2/generated_tests/
    This prevents test files from different repos overwriting each other.
    """
    repo_dir = os.path.dirname(os.path.abspath(filepath))
    return os.path.join(repo_dir, "generated_tests")


def get_test_file(filepath: str) -> str:
    """
    Returns the absolute path for the generated test file.
    """
    stem      = os.path.basename(filepath).replace(".py", "")
    tests_dir = get_tests_dir(filepath)
    return os.path.join(tests_dir, f"test_{stem}.py")


def generate_tests_for_file(filepath: str) -> str:
    tests_dir = get_tests_dir(filepath)
    os.makedirs(tests_dir, exist_ok=True)
    match_owner(tests_dir, os.path.dirname(tests_dir))

    with open(filepath, "r") as f:
        source_code = f.read()

    filename  = os.path.basename(filepath)
    stem      = os.path.basename(filepath).replace(".py", "")
    test_path = os.path.join(tests_dir, f"test_{stem}.py")

    print(f"  [TestGen] Generating tests for: {filepath}")

    prompt = f"""You are an expert Python test engineer.

Write pytest test cases for ALL functions in this file.

FILE: {filename}

SOURCE CODE:
{source_code}

REQUIREMENTS:
1. Write 2-3 test cases per function — normal input, edge cases (empty list, zero, None)
2. Test the INTENDED correct behavior — what the function SHOULD do, not what it currently does
   - If a function should return False for empty input, test that it returns False
   - If a function should return None for empty input, test that it returns None
   - Do NOT write tests that expect exceptions unless the function explicitly raises them
3. Import correctly: from {stem} import <function_names>
4. Add this at the top so imports work inside Docker sandbox:
   import sys, os
   sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
5. Each test function must start with test_
6. Do not use any external libraries beyond pytest
7. Do not test private methods (starting with _)
8. One assertion per test where possible
9. For class methods, instantiate the class properly

CRITICAL: Only import pytest at the top if you actually use pytest.raises().
Otherwise just import the functions directly — pytest discovers tests without needing to import pytest.

Respond with ONLY valid Python code. No markdown, no backticks, no explanation.
"""

    test_code = strip_fences(
        complete("testgen", prompt, max_tokens=2000, temperature=0.1).text)

    with open(test_path, "w") as f:
        f.write(test_code)
    match_owner(test_path, tests_dir)

    print(f"  [TestGen] Tests written to: {test_path}")
    return test_path


def generate_tests_for_repo(directory: str, only: list = None):
    """
    Generate tests for Python files in a directory. Called by crawler during
    Phase 4. With `only`, tests are (re)generated just for those files plus
    any file that has no test file yet.
    """
    from ignore import find_source_files
    for filepath in find_source_files(directory):
        if os.path.basename(filepath) == '__init__.py':
            continue
        if only is not None and filepath not in only \
                and os.path.exists(get_test_file(filepath)):
            continue
        generate_tests_for_file(filepath)
