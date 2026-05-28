"""
Reusable text-formatting helpers shared between html_utils and telegram_utils.

Previously the colon-normalization and blockquote-alignment regex blocks were
copy-pasted line-for-line in both modules. Any future tweak had to be applied
in two places. This module is the single source of truth.

Behavior is identical to the original inline blocks.
"""
import re


def normalize_colons(text: str) -> str:
    """
    Glue colons to the preceding word/tag and ensure exactly one space after
    them. Avoids breaking URL protocols (https://, http://, magnet:).

    This is the EXACT logic that used to live inline both in
    ``utils/html_utils.clean_description_html`` and in
    ``utils/telegram_utils.split_html_text``.
    """
    # Move trailing spaces out of bold/strong tags first to clean the boundaries
    text = re.sub(r'([\s\u200b\xa0]+)(</(?:b|strong)>)', r'\2\1', text)

    # Glue colon inside bold/strong tags and push trailing spaces out:
    #   <b>Word : </b>  ->  <b>Word:</b>
    text = re.sub(
        r'<(b|strong)>([^:<]+?)(?:[\s\u200b\xa0]*:[\s\u200b\xa0]*)</\1>',
        r'<\1>\2:</\1> ',
        text,
    )

    # Clean spaces/newlines before colons outside/after tags:
    #   <b>Word</b>  :  ->  <b>Word</b>:
    text = re.sub(
        r'(</(?:b|strong|i|em|u|ins|code|a)>)[\s\u200b\xa0\n]*:',
        r'\1:',
        text,
    )

    # Clean spaces/newlines before colons in plain words (except inside URL
    # protocols or magnet links):
    text = re.sub(
        r'(?<!http)(?<!https)(?<!magnet)(\w)[\s\u200b\xa0\n]*:',
        r'\1:',
        text,
    )

    # Snap any orphaned colon at the start of a line back to the end of the
    # previous line (attached)
    text = re.sub(r'\n+\s*:', ':', text)

    # Ensure exactly one space after a colon if it is followed by non-newline
    # text. Exclude URL protocols (https://, http://, magnet:) so we never
    # break links.
    text = re.sub(r'(?<!https)(?<!http)(?<!magnet):(?=[^\s\n<])', ': ', text)

    # Collapse multiple spaces/tabs after a colon into a single space
    text = re.sub(r':[ \t\u200b\xa0]{2,}', ': ', text)

    # Safety: restore any colon damage inside href attributes (e.g. "https:
    # //" -> "https://")
    text = re.sub(
        r'href="([^"]*)"',
        lambda m: 'href="' + m.group(1)
        .replace(': //', '://')
        .replace(': ?', ':?')
        .replace(': #', ':#') + '"',
        text,
    )
    return text


def align_blockquotes(text: str) -> str:
    """
    Trim whitespace around <blockquote> tags so split parts don't end up with
    empty lines on the inside or outside of a quote.
    """
    text = re.sub(r'\s*<blockquote>\s*', '\n<blockquote>', text)
    text = re.sub(r'\s*</blockquote>\s*', '</blockquote>\n', text)
    text = re.sub(r'<blockquote>\s*', '<blockquote>', text)
    text = re.sub(r'\s*</blockquote>', '</blockquote>', text)
    return text
