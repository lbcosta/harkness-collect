# harkness-collect

Coletor auxiliar da pesquisa [`lbcosta/harkness-research`](https://github.com/lbcosta/harkness-research) (antes `lbcosta/harkness`). Este repositório é público só para usar
minutos gratuitos do GitHub Actions. Ele baixa comentários e reviews de issues e PRs
**públicos** listados em `targets.tsv` e grava um JSONL por repositório em `data/`.

- `targets.tsv`: o que coletar (repo, número, tipo, contagem de comentários, critério de seleção, título).
- `collect.py`: coletor (GraphQL com fallback para REST; só biblioteca padrão).
- `.github/workflows/collect.yml`: roda quando `targets.tsv` ou o coletor mudam.
- `data/_status.json`: resumo da última execução.

Os dados são públicos na origem; aqui ficam apenas copiados para análise.
