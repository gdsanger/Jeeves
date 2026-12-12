"""AI gateway.

The single path to language models: resolve provider and model from the skill, check budget,
call, book costs.

Invariant: No code calls a provider SDK directly, except the agent runner for Agent SDK / Claude
Code.
"""
