from importlib.util import find_spec

# azure-functions supports Python < 3.13 only; the function app's tests run where it installs.
collect_ignore = [] if find_spec("azure.functions") else ["test_function_app.py"]
