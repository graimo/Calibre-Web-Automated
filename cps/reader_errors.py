# SPDX-License-Identifier: GPL-3.0-or-later
"""Diagnostics shared by the reading assistant worker, Bedrock and its clients."""

import os
import traceback

from flask_babel import gettext as _

from . import logger

log = logger.create()


class ReaderError(ValueError):
    """Only pass fixed codes, validated provider identifiers and numeric counters."""

    def __init__(self, code, detail=""):
        super().__init__(code)
        self.code = code
        self.detail = detail


def record(ref, error, stage, step=0, tool="-"):
    code = error.code if isinstance(error, ReaderError) else "internal"
    detail = error.detail if isinstance(error, ReaderError) else "-"
    # A normal traceback can include SQL parameters, URLs or passages in the exception message.
    frames = traceback.extract_tb(error.__traceback__)
    where = " > ".join(f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in frames[-5:])
    log.warning("Reading assistant ref=%s stage=%s step=%s tool=%s code=%s type=%s detail=%s at=%s",
                ref, stage, step, tool, code, type(error).__name__, detail, where)
    return code


def message(code):
    if code == "output_limit":
        return _("Bedrock reached the output limit before completing the answer. Try a narrower question.")
    if code == "timeout":
        return _("The inference service took too long to respond. Try again in a moment.")
    if code == "access":
        return _("Bedrock denied access. Ask the administrator to check the API key and model permissions.")
    if code == "model_request":
        return _("Bedrock rejected the request. Test the selected model in Reading assistant settings.")
    if code == "busy":
        return _("Bedrock is busy or its quota was reached. Try again later.")
    if code == "filtered":
        return _("Bedrock stopped this response because of a content filter.")
    if code == "model_reply":
        return _("The model returned an unusable answer or tool call. Test tool use in Reading assistant settings.")
    if code == "citation":
        return _("The model cited a source outside the search results.")
    if code == "lookup_limit":
        return _("The model used all its lookups before answering. Try a more specific question.")
    if code == "context_limit":
        return _("The conversation is too long. Start a new conversation or narrow the question.")
    if code == "provider":
        return _("CWA could not complete the request to the inference service.")
    return _("CWA could not finish the lookup. The administrator can find the cause in the CWA log.")
