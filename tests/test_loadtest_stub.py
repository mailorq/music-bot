import json

from loadtest.ids import next_id
from loadtest.telegram_stub import latest, record_callbacks, take_callback


def test_stub_records_view_then_download_for_same_user() -> None:
    user_id = 123456789
    latest.pop(user_id, None)
    record_callbacks(
        user_id,
        json.dumps(
            {"inline_keyboard": [[{"text": "view", "callback_data": "view:abcdefghijkl:0"}]]}
        ),
    )
    record_callbacks(
        user_id,
        json.dumps(
            {
                "inline_keyboard": [
                    [{"text": "download", "callback_data": "download:abcdefghijkl:0"}]
                ]
            }
        ),
    )

    assert latest[user_id] == {
        "view": "view:abcdefghijkl:0",
        "download": "download:abcdefghijkl:0",
    }
    assert take_callback(user_id, "view") == "view:abcdefghijkl:0"
    assert take_callback(user_id, "download") == "download:abcdefghijkl:0"
    assert user_id not in latest


def test_load_ids_fit_telegram_integer_and_do_not_repeat() -> None:
    identifiers = {next_id() for _ in range(1000)}
    assert len(identifiers) == 1000
    assert all(0 < identifier < (1 << 63) for identifier in identifiers)
