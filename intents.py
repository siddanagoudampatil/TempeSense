"""
The chat's interpretation step: what a message wants, decided before any
dataset routing or ArcGIS request.

Every message gets one of five intents:

- conversation: a greeting, thanks or "what can you do?"; a predefined reply;
- data: a standalone question for one of the registered sources;
- follow_up: a count or an edit of the previous answer ("yesterday?",
  "only thefts", "how many of those?");
- ambiguous: a question back, naming the sources it could mean;
- out_of_scope: something no registered source can answer, including a
  request to use another API or URL; a predefined scope reply.

Clear cases are decided by rules, with no LLM call. Anything else goes to the
model once, which must answer with a structured intent; the reply is
validated, and a malformed or unclear one becomes a clarification, never a
query. The model never supplies a URL, a date or reply text other than a
clarifying question: the endpoint comes from the tool registry, dates from
the date rules, and every other reply is predefined here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from dates_and_coverage import DateWindow, UnsupportedDateError, parse_date_window, strip_date_phrases
from run_municipal_agent import (
    LLM_TIMEOUT_SECONDS,
    BudgetExhausted,
    CategoryFilter,
    LLMUnavailableError,
    MunicipalAgent,
    QueryContext,
    QueryContractError,
    asks_for_realtime_crew_location,
    grouped_count_phrase,
    parse_json_object,
)

CONVERSATION, DATA, FOLLOW_UP, AMBIGUOUS, OUT_OF_SCOPE = "conversation", "data", "follow_up", "ambiguous", "out_of_scope"
INTENTS = (CONVERSATION, DATA, FOLLOW_UP, AMBIGUOUS, OUT_OF_SCOPE)
INTENT_PROMPT_PREFIX = "You are the conversation interpreter for TempeSense"

# ==============================================================================
# Follow-ups
# ==============================================================================
COUNT, EDIT, MODEL_EDIT = "count", "edit", "model_edit"

# A count that refers back to the previous answer and names nothing new. A
# question that names its own subject ("How many closures are on Mill Ave?")
# does not match and runs as a new question.
_COUNT_FOLLOW_UP = re.compile(
    r"^\s*(?:and|so|ok(?:ay)?|now)?[\s,]*"
    r"(?:how\s+many(?:\s+(?:are|is|were)\s+(?:there|they|those|these|that))?(?:\s+of\s+(?:them|those|these))?"
    r"|count\s+(?:them|those|these|that)"
    r"|what(?:'s|\s+is)\s+the\s+(?:total|count))"
    r"(?:\s+(?:in\s+total|altogether|total))?\s*[?.!]*\s*$",
    re.IGNORECASE,
)
# "How many yesterday?" is a date edit that also asks for a count.
_HOW_MANY_PREFIX = re.compile(
    r"^\s*(?:(?:and|so|ok(?:ay)?|now)[\s,]+)?how\s+many(?:\s+(?:are|were)\s+there)?\b", re.IGNORECASE
)
# Wording that marks a message as a change to the previous answer, not a new question.
_REFINEMENT_CUE = re.compile(
    r"^\s*(?:(?:and|but|ok(?:ay)?|so|now)[\s,]+)?(?:only|just|what\s+about|how\s+about|same\s+but"
    r"|(?:narrow|limit|filter|restrict)(?:\s+(?:it|this|that|them|those))?(?:\s+down)?\s+to)\b"
    r"|\bonly\s*[?.!]*\s*$",
    re.IGNORECASE,
)
# Words that carry no subject of their own in a follow-up ("what about yesterday?").
_FILLER_WORDS = frozenset(
    "what about how and but ok okay so now then only just for from on in the ones those them these that "
    "same please show me list any were was there happened reported instead of 's s "
    "narrow limit filter restrict it this down to".split()
)


@dataclass(frozen=True)
class FollowUp:
    """A message read as a follow-up: what kind, and the parts the rules recognized."""

    kind: str  # COUNT, EDIT (no model needed) or MODEL_EDIT (the model proposes a narrowing).
    date_window: Optional[DateWindow] = None
    date_error: Optional[str] = None
    categories: Tuple[CategoryFilter, ...] = ()
    count: bool = False


def is_count_follow_up(question: str) -> bool:
    """True for a count that refers to the previous answer and names no subject of its own."""
    return bool(_COUNT_FOLLOW_UP.match(question))


def classify_follow_up(question: str, today: date, categories: Iterable[CategoryFilter]) -> Optional[FollowUp]:
    """
    Read a message as a follow-up, or return None for a standalone question.

    A follow-up is a bare count; a message made only of a date, offense
    categories and filler words ("yesterday?", "only thefts", "just shoplifting
    today", "how many yesterday?"), where a category needs a cue such as
    "only" or "just"; or a message that starts with such a cue and names
    something the rules do not know, which the model is asked to turn into one
    narrowing condition.
    """
    if is_count_follow_up(question):
        return FollowUp(COUNT)
    text, count = question, False
    how_many = _HOW_MANY_PREFIX.match(text)
    if how_many:
        text, count = text[how_many.end():], True

    date_window, date_error = _dates_in(text, today)
    rest = strip_date_phrases(text)
    named: List[CategoryFilter] = []
    for category in categories:
        if category.phrase.search(rest):
            named.append(category)
            rest = category.phrase.sub(" ", rest)

    content = [word for word in re.findall(r"[a-z0-9']+", rest.lower()) if word not in _FILLER_WORDS]
    has_date = date_window is not None or date_error is not None
    has_cue = bool(_REFINEMENT_CUE.search(question))
    if not content:
        # Without a cue, a category is a subject of its own: "How many thefts?" and
        # "thefts yesterday?" are new questions about all of Tempe.
        if named and not has_cue:
            return None
        if named or has_date:
            return FollowUp(EDIT, date_window, date_error, tuple(named), count)
        return None
    if has_cue and not count:
        # The model reads the whole message; recognized dates still come from the rules.
        return FollowUp(MODEL_EDIT, date_window, date_error)
    return None


def _dates_in(text: str, today: date) -> Tuple[Optional[DateWindow], Optional[str]]:
    try:
        return parse_date_window(text, today), None
    except UnsupportedDateError as error:
        return None, str(error)


def all_categories(agent: MunicipalAgent) -> List[CategoryFilter]:
    """Every source's categories, so a category named for the wrong source is still recognized."""
    return [category for tool in agent.registry.list_tools() for category in tool.category_filters]


# ==============================================================================
# Conversation, scope and topic rules
# ==============================================================================
_GREETING = r"hi|hello|hey|hiya|howdy|good\s+(?:morning|afternoon|evening|day)"
_THANKS = r"thanks|thank\s+you|thx|ty|cheers|much\s+appreciated|appreciate\s+it"
_ACKNOWLEDGEMENT = r"ok(?:ay)?|cool|great|awesome|perfect|nice|got\s+it|that\s+helps"
_GOODBYE = r"bye|goodbye|see\s+you"
# Pleasantries before (or instead of) a question: "Hi, show closures on Mill Ave".
_LEADING_PLEASANTRIES = re.compile(
    rf"^\s*(?:(?:{_GREETING}|{_THANKS}|{_ACKNOWLEDGEMENT}|{_GOODBYE})"
    r"(?:\s+(?:there|so\s+much|a\s+lot|again|everyone|tempesense))?\b[\s,!.;:—–-]*)+",
    re.IGNORECASE,
)
_CAPABILITY = re.compile(
    r"^\s*(?:what|which)\s+(?:can|could|do|should)\s+(?:you|i)\s+(?:do|ask|help(?:\s+me)?(?:\s+with)?|answer|search|look\s+up|cover)\b"
    r"|^\s*(?:what|which)\s+(?:sorts?|kinds?|types?)\s+of\s+(?:info(?:rmation)?|data|questions|things)\b"
    r"|^\s*what\s+(?:info(?:rmation)?|data|datasets|sources)\s+(?:do|can)\s+you\b"
    r"|^\s*(?:how\s+(?:does\s+this|do\s+(?:i|you))\s+work|what\s+are\s+you|who\s+are\s+you|what\s+is\s+(?:this|tempesense))\b"
    r"|^\s*help\s*[?.!]*\s*$",
    re.IGNORECASE,
)
# A request to query somewhere other than the registered layers.
_OTHER_SOURCE = re.compile(
    r"https?://|www\.|\b[\w-]+\.(?:com|org|gov|net|io)\b"
    r"|\b(?:apis?|endpoints?|feature\s*servers?|rest\s+services?|urls?|websites?|web\s+pages?)\b",
    re.IGNORECASE,
)
# Details no source records: people, not places or events. A listing would not answer these.
_UNRECORDED_DETAILS = re.compile(
    r"\b(?:suspects?|victims?|officers?|perpetrators?|offenders?|witness(?:es)?)\b"
    r"|\bwho\s+(?:did|committed|was\s+(?:arrested|charged|responsible))\b"
    r"|\bnames?\s+of\s+the\s+(?:person|people|suspect|victim)",
    re.IGNORECASE,
)
# Topics shared by more than one source: a data question, routed by the agent.
_SHARED_TOPIC = re.compile(r"\bconstruction\b", re.IGNORECASE)


def _topic_pattern(words: Iterable[str]) -> Optional["re.Pattern[str]"]:
    words = list(words)
    return re.compile(rf"\b(?:{'|'.join(words)})\b", re.IGNORECASE) if words else None


def sources_named(agent: MunicipalAgent, text: str) -> Set[str]:
    """The registered sources whose topic words or categories a message uses."""
    named = set()
    for tool in agent.registry.list_tools():
        pattern = _topic_pattern(tool.topic_words)
        if (pattern is not None and pattern.search(text)) or any(c.phrase.search(text) for c in tool.category_filters):
            named.add(tool.name)
    return named


# ==============================================================================
# Interpretations
# ==============================================================================
@dataclass(frozen=True)
class Interpretation:
    """
    What a message wants. question is the message without leading pleasantries.
    message is the reply or clarifying question for intents that run no query.
    decided_by is "rules" or "model".
    """

    intent: str
    question: str
    decided_by: str
    message: Optional[str] = None
    follow_up: Optional[FollowUp] = None
    dataset: Optional[str] = None  # A registered tool name, set when the model classified a data question.
    llm_calls: int = 0
    needs_model: bool = False  # True when answering will call the model (routing, extraction or narrowing).


def interpret(agent: MunicipalAgent, message: str, context: Optional[QueryContext]) -> Interpretation:
    """Decide what a message wants: by rules when they are clear, otherwise by one validated model call."""
    by_rules = interpret_by_rules(agent, message, context)
    if by_rules is not None:
        return by_rules
    return _interpret_by_model(agent, without_pleasantries(message), context)


def interpret_by_rules(agent: MunicipalAgent, message: str, context: Optional[QueryContext]) -> Optional[Interpretation]:
    """The rules' interpretation, or None when the wording needs the model."""
    question = without_pleasantries(message)
    if not question.strip(" ?.!,"):
        return Interpretation(CONVERSATION, question, "rules", message=_pleasantry_reply(message, context))
    if _CAPABILITY.search(question):
        return Interpretation(CONVERSATION, question, "rules", message=capability_message(agent))
    if _OTHER_SOURCE.search(question):
        return Interpretation(OUT_OF_SCOPE, question, "rules", message=other_source_message(agent))
    if _UNRECORDED_DETAILS.search(question):
        return Interpretation(OUT_OF_SCOPE, question, "rules", message=limitation_message(agent))
    # Grouped counts and real-time crew questions are refused by the agent, with no model call.
    if grouped_count_phrase(question) is not None or asks_for_realtime_crew_location(question):
        return Interpretation(DATA, question, "rules")

    follow_up = classify_follow_up(question, agent.today(), all_categories(agent))
    named = sources_named(agent, question)
    if follow_up is not None:
        if follow_up.kind != MODEL_EDIT:
            return Interpretation(FOLLOW_UP, question, "rules", follow_up=follow_up)
        # "What about building permits on Mill Ave?" names another source: a new question.
        if named and (context is None or context.tool_name not in named):
            return Interpretation(DATA, question, "rules", needs_model=True)
        return Interpretation(FOLLOW_UP, question, "rules", follow_up=follow_up, needs_model=context is not None)
    if named or _SHARED_TOPIC.search(question):
        return Interpretation(DATA, question, "rules", needs_model=True)
    return None


def _interpret_by_model(agent: MunicipalAgent, question: str, context: Optional[QueryContext]) -> Interpretation:
    budget = agent.budget_factory()
    messages = [
        {"role": "system", "content": _intent_prompt(agent, context)},
        {"role": "user", "content": question},
    ]
    try:
        timeout = budget.start_llm_call(LLM_TIMEOUT_SECONDS)
        reply = parse_json_object(agent.llm.complete(messages, timeout))
    except (LLMUnavailableError, QueryContractError, BudgetExhausted):
        # Unreadable is unclear: ask, never guess a dataset.
        return _unclear(agent, question, budget.llm_calls)
    return _validated(agent, question, context, reply, budget.llm_calls)


def _validated(
    agent: MunicipalAgent, question: str, context: Optional[QueryContext], reply: Mapping[str, Any], llm_calls: int
) -> Interpretation:
    """The model's structured intent, checked field by field; anything unexpected is unclear."""
    intent = reply.get("intent")
    if intent == DATA:
        dataset = reply.get("dataset")
        if not isinstance(dataset, str) or agent.registry.get(dataset) is None:
            return _unclear(agent, question, llm_calls)
        return Interpretation(DATA, question, "model", dataset=dataset, llm_calls=llm_calls, needs_model=True)
    if intent == FOLLOW_UP:
        follow_up = _model_follow_up(question, agent.today(), reply.get("follow_up"))
        if follow_up is None:
            return _unclear(agent, question, llm_calls)
        return Interpretation(
            FOLLOW_UP, question, "model", follow_up=follow_up, llm_calls=llm_calls,
            needs_model=follow_up.kind == MODEL_EDIT,
        )
    if intent == AMBIGUOUS:
        return Interpretation(
            AMBIGUOUS, question, "model", message=_clarifying_question(agent, reply.get("clarifying_question")),
            llm_calls=llm_calls,
        )
    if intent == OUT_OF_SCOPE:
        return Interpretation(OUT_OF_SCOPE, question, "model", message=scope_message(agent), llm_calls=llm_calls)
    if intent == "unanswerable":
        return Interpretation(OUT_OF_SCOPE, question, "model", message=limitation_message(agent), llm_calls=llm_calls)
    if intent == CONVERSATION:
        return Interpretation(CONVERSATION, question, "model", message=capability_message(agent), llm_calls=llm_calls)
    return _unclear(agent, question, llm_calls)


def _model_follow_up(question: str, today: date, kind: Any) -> Optional[FollowUp]:
    """A follow-up of the kind the model named; its dates still come from the date rules."""
    date_window, date_error = _dates_in(question, today)
    if kind == "count":
        if date_window is not None or date_error is not None:
            return FollowUp(EDIT, date_window, date_error, count=True)
        return FollowUp(COUNT)
    if kind == "dates":
        if date_window is None and date_error is None:
            return None
        return FollowUp(EDIT, date_window, date_error)
    if kind == "narrow":
        return FollowUp(MODEL_EDIT, date_window, date_error)
    return None


def _unclear(agent: MunicipalAgent, question: str, llm_calls: int) -> Interpretation:
    return Interpretation(AMBIGUOUS, question, "model", message=clarifying_message(agent), llm_calls=llm_calls)


def _clarifying_question(agent: MunicipalAgent, proposed: Any) -> str:
    # The model's question is shown only if it is one short question; otherwise the fixed one.
    if isinstance(proposed, str) and 0 < len(proposed.strip()) <= 200 and proposed.strip().endswith("?"):
        return f"{proposed.strip()} {_examples_sentence(agent)}"
    return clarifying_message(agent)


def _intent_prompt(agent: MunicipalAgent, context: Optional[QueryContext]) -> str:
    sources = "\n".join(f"- {tool.name}: {tool.description}" for tool in agent.registry.list_tools())
    if context is None:
        previous = "none"
    else:
        tool = agent.registry.get(context.tool_name)
        previous = f"{tool.display_name if tool else context.tool_name}, filter {context.filter_where}"
        if context.date_window is not None:
            previous += f", dates {context.date_window.describe()}"
    return (
        f"{INTENT_PROMPT_PREFIX}, a chat assistant that answers questions only from these City of Tempe "
        f"open data sources:\n{sources}\n\n"
        f"Previous answer in this conversation: {previous}.\n\n"
        "Classify the user's latest message. Reply with only a JSON object with these keys:\n"
        '{"intent": "data" | "follow_up" | "ambiguous" | "unanswerable" | "out_of_scope" | "conversation", '
        '"dataset": "<source name, for data>", "follow_up": "count" | "dates" | "narrow", '
        '"clarifying_question": "<one short question, for ambiguous>"}\n'
        "- data: a standalone question one source can answer; set dataset to that source's name. An explicit "
        "request for everything in Tempe, such as \"recent offenses across Tempe\", is data.\n"
        "- follow_up: only when there is a previous answer and the message changes it or asks about it. "
        "count: how many records it has; dates: only its dates change; narrow: keep some of its records.\n"
        "- ambiguous: it might be answerable but does not say which source, place or subject is meant.\n"
        "- unanswerable: it is about these sources but asks for something their records do not hold "
        "(names, live locations, causes, predictions).\n"
        "- out_of_scope: none of the sources is about it.\n"
        "- conversation: a greeting, thanks, or a question about what you can do.\n"
        "Never guess a source for a vague message; choose ambiguous."
    )


def without_pleasantries(message: str) -> str:
    """The message without leading greetings, thanks or acknowledgements."""
    match = _LEADING_PLEASANTRIES.match(message)
    return message[match.end():] if match else message


# ==============================================================================
# Predefined replies
# ==============================================================================
def _source_list(agent: MunicipalAgent) -> str:
    return ", ".join(tool.display_name for tool in agent.registry.list_tools())


def _examples_sentence(agent: MunicipalAgent) -> str:
    examples = [f"\"{tool.example_question}\"" for tool in agent.registry.list_tools() if tool.example_question]
    return f"For example: {', '.join(examples)}." if examples else ""


def capability_message(agent: MunicipalAgent) -> str:
    return (
        f"I'm TempeSense. I answer questions from three City of Tempe open data sources: {_source_list(agent)}. "
        "I can list records with their IDs or report how many the source holds, for a place, a category or dates "
        "such as today, yesterday or this weekend. "
        f"{_examples_sentence(agent)} After an answer, you can follow up with \"yesterday?\", \"only thefts\" "
        "or \"how many are there?\"."
    )


def scope_message(agent: MunicipalAgent) -> str:
    return (
        f"That is outside what TempeSense can look up. It answers only from {_source_list(agent)}. "
        f"{_examples_sentence(agent)}"
    )


def other_source_message(agent: MunicipalAgent) -> str:
    return (
        "TempeSense queries only its three registered City of Tempe layers and cannot use another API, URL or "
        f"website. It can answer from {_source_list(agent)}. {_examples_sentence(agent)}"
    )


def limitation_message(agent: MunicipalAgent) -> str:
    holdings = " ".join(f"{tool.display_name}: {tool.description}" for tool in agent.registry.list_tools())
    return (
        "The sources TempeSense uses do not record that. What they hold: "
        f"{holdings} {_examples_sentence(agent)}"
    )


def demo_scope_message(agent: MunicipalAgent) -> str:
    """The demo's reply to wording only a model could interpret: the scope, and what the demo can do."""
    return (
        f"TempeSense answers only from {_source_list(agent)}. This demo has no model, so it cannot interpret "
        f"that question; it answers its example questions and follow-ups to them. {_examples_sentence(agent)}"
    )


def clarifying_message(agent: MunicipalAgent) -> str:
    return (
        "I'm not sure what to look up. Do you mean police offense reports, street closures, or building "
        f"permits, and for which place or dates? {_examples_sentence(agent)}"
    )


def _pleasantry_reply(message: str, context: Optional[QueryContext]) -> str:
    if re.search(rf"\b(?:{_GOODBYE})\b", message, re.IGNORECASE):
        return "Goodbye!"
    if re.search(rf"\b(?:{_THANKS}|{_ACKNOWLEDGEMENT})\b", message, re.IGNORECASE):
        if context is not None:
            return "You're welcome. Ask a follow-up such as \"how many are there?\", or a new question."
        return "You're welcome. Ask about offenses, street closures or building permits in Tempe any time."
    return (
        "Hi! I answer questions about Tempe police offense reports, street closures and building permits. "
        "What would you like to look up?"
    )


def describe(interpretation: Interpretation) -> Dict[str, Any]:
    """The interpretation as the web response reports it."""
    return {"intent": interpretation.intent, "interpreted_by": interpretation.decided_by}
