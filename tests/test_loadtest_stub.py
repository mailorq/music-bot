import json

from loadtest.telegram_stub import latest, record_callbacks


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
