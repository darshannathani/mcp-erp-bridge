"""Making text from agents and the ERP safe to read. Escaping is Jinja's work."""

import unicodedata

# Control, format (bidirectional controls, zero width), surrogate, private, unassigned and
# line or paragraph separators.
_HIDDEN_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
# Characters of other categories that show as nothing.
_BLANK = {
    *(0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0),
    *range(0x180B, 0x1810),
    *range(0xFE00, 0xFE10),
    *range(0xE0100, 0xE01F0),
}


def visible(text: str) -> str:
    """The text with every character that hides or reorders others written as [U+XXXX]."""
    return "".join(
        " "
        if character in "\t\r\n"
        else f"[U+{ord(character):04X}]"
        if unicodedata.category(character) in _HIDDEN_CATEGORIES or ord(character) in _BLANK
        else character
        for character in text
    )
