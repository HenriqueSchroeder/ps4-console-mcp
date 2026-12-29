class RemotePlayError(Exception):
    """The console refused, dropped or never answered; the message is meant for the user."""


class Refused(RemotePlayError):
    """Trying again will not help: something has to be fixed first."""


REASONS = {
    0x80108B02: "the account id does not match a user on the console",
    0x80108B09: "registration refused: wrong or expired PIN",
    0x80108B10: "another Remote Play client is connected to the console",
    0x80108B11: "the console wants another Remote Play version",
    0x80108B15: "Remote Play crashed on the console; restart the console",
}
LASTING = {0x80108B02, 0x80108B11, 0x80108B15}


def reason(code_hex: str | None) -> tuple[int, str]:
    """Code and text of an RP-Application-Reason header."""
    try:
        code = int(code_hex or "", 16)
    except ValueError:
        return 0, "no reason given"
    return code, REASONS.get(code, f"reason {code:#010x}")
