"""Декларативный GraphQL-слой: единственное место знаний о схеме playerok.com.

`operations/**.graphql` — операции по доменам; `_fragments/` — общие фрагменты;
`persisted.json` — сайтые APQ-хэши; `registry.py` — СГЕНЕРИРОВАН реестром
(`tools/graphql/build_registry.py`, гейт `--check`).
"""
