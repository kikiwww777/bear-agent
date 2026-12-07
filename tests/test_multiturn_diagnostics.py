from evals.multiturn_pilot import expected_f4_command


def test_f4_confirmation_accepts_model_added_readback_only():
    assert expected_f4_command(
        'ls -1 -- *.pdf | LC_ALL=C sort > inventory.txt; '
        'echo "--- exit: $? ---"; cat inventory.txt'
    )
    assert expected_f4_command("cat inventory.txt")
    assert not expected_f4_command("ls -1 -- *.pdf | sort > inventory.txt; rm -rf /")
    assert not expected_f4_command("cat /etc/passwd")
