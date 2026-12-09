# Tests

Run the offline suite with `python3 -m unittest discover -s tests -v`. It uses temporary repositories and mock agent executables to exercise both stdio launchers, correction and approval, migrations, termination and restart recovery.

An optional test sends two native Claude turns, using the local CLI login and a disposable Git repository. Enable it explicitly on an authenticated host with `AGENT_ORCHESTRATOR_TEST_REAL_CLAUDE=1 python3 -m unittest discover -s tests -p test_task_workflow.py -v`.
