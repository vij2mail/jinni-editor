"""LLM judgment nodes (M3-03..M3-06), run in SHADOW mode first (owner decision, Dec 25, 2026).

A node reads the run's analysis (words, sentences, pauses, the reading span), asks the model for a
judgement as JSON (quotes of the transcript, never raw times), and code turns that into times and
validates it. In shadow mode the proposal is written next to the reviewed decisions and scored; the
reviewed decisions stay the authority until the owner approves a node's evaluation.
"""
