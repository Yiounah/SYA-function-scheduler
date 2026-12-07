"""Curated examples for the research activities explicitly named in a goal or task."""

import re


_SKILLS = (
    (
        "paper-architecture", 1,
        r"(?:论文|模型|方法)(?:的)?(?:架构|框架)|(?:paper|method) architecture",
        ("Identify the method's inputs and outputs.", "Trace one example across the modules.",
         "Draw the module diagram and link one design claim to an experiment."),
    ),
    (
        "paper-reading", 1,
        r"(?:精读|阅读|读懂|分析|梳理).{0,8}(?:论文|文献)|(?:论文|文献)(?:阅读|精读)"
        r"|\b(?:read(?:ing)?|analy[sz](?:e|ing))\b.{0,40}\b(?:papers?|articles?)\b|\bpaper reading\b",
        (
            "Identify the research question and cite the passage that states it.",
            "Trace one method from its inputs to its outputs.",
            "Record one result with its table or figure and one limitation.",
        ),
    ),
    (
        "paper-collection", 1,
        r"(?:收集|搜集|检索|筛选|查找).{0,8}(?:文献|论文)|(?:文献|论文)(?:检索|收集|筛选)"
        r"|\b(?:collect(?:ing)?|find(?:ing)?|screen(?:ing)?)\b.{0,40}\b(?:papers?|articles?)\b"
        r"|\b(?:paper collection|literature search)\b",
        (
            "Write a search query and inclusion criteria for the research question.",
            "Screen a small batch of titles and abstracts against the criteria.",
            "Save a deduplicated shortlist with a source and reason for each inclusion.",
        ),
    ),
)


def research_skills(activity: str) -> list[dict]:
    return [
        {"id": skill, "version": version, "appliesTo": skill, "steps": list(examples), "expectedOutput": examples[-1], "examples": list(examples)}
        for skill, version, pattern, examples in _SKILLS
        if re.search(pattern, activity, re.IGNORECASE)
    ]
