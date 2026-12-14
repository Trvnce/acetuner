from acetuner.engine.aceclient import upload_rates

A = "658946dc" + "0" * 32
B = "de2bcb09" + "0" * 32
C = "b948a9bd" + "0" * 32


def ev(text):
    return {"at": 0, "level": "INFO", "text": text}


def test_upload_rates_from_last_status_line():
    status = {
        "channels": [
            {
                "id": A,
                "closed": None,
                "events": [
                    ev(
                        "658946dc: out 488 KB/s, live 488 KB/s, 0s behind the live edge, up 59 KB/s to 4, 16 peers"
                    ),
                    ev("peer 5.231.25.231:10021 sent CLOSE: b''"),
                    ev(
                        "658946dc: out 70 KB/s, live 70 KB/s, 0s behind the live edge, up 16 KB/s to 4, 8 peers"
                    ),
                ],
            },
            # abierto pero su última línea no sube nada
            {
                "id": B,
                "closed": None,
                "events": [ev("de2bcb09: out 489 KB/s, 2 peers (1 unchoked, 0 incoming)")],
            },
            # cerrado: no cuenta
            {"id": C, "closed": 1.0, "events": [ev("b948a9bd: out 1 KB/s, up 99 KB/s to 1")]},
        ]
    }
    assert upload_rates(status) == {A: 16, B: 0}
    assert upload_rates({}) == {}
