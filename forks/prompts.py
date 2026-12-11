"""The prompts the app composes (provider-neutral, docs/features/provider-interface.md rule 7)."""


def build_prompt(selection, question, role):
    """The fork_quote_v1 template: a thread's opening prompt quotes the passage it was forked from."""
    who = "your earlier reply" if role == "assistant" else "my earlier message"
    quoted = "\n".join("> " + line for line in selection.strip().splitlines())
    return ("I'm picking this conversation up from a specific point. "
            f"Regarding this passage from {who}:\n\n{quoted}\n\n{question.strip()}\n")
