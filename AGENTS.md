# Instruções para agentes

Regras para quem altera este acervo, humano ou agente. Vieram das auditorias de 09/12/2026 (PRs #608 e #610).

## Contagem

- Em 09/12/2026 a recontagem deu **94.871 IDs únicos em 261 órgãos**. O número foi contado no acervo, não somado de lotes. O total anterior de 93.728 era uma base antiga mais um delta declarado, e estava errado.
- Todo número público (README.md, COBERTURA.md, tribunais/README.md) sai de `python3 scripts/checar.py`. Para regravar totais e a tabela por órgão, use `python3 scripts/checar.py --escrever`. Não escreva total à mão nem some deltas de lotes.
- A CI (`.github/workflows/checar.yml`) roda `scripts/checar.py` em todo push e PR e falha se algum total ou a tabela divergir da contagem.
- A regra de contagem está no README e no cabeçalho de `scripts/checar.py`.

## Fontes e proveniência

- Nunca invente proveniência, fonte, URL, data de captura ou SHA-256. Se não for possível confirmar, deixe pendente e diga isso.
- Se o link de uma fonte morreu:
  - Aponte para o caminho atual da fonte oficial, conferindo o SHA-256 contra o registrado na ficha quando houver. Se não houver caminho atual, use uma cópia do web.archive.org.
  - Anote na ficha a troca, a data e o motivo (por exemplo, HTTP 404 no endereço antigo).
  - Se o SHA-256 não bater, não troque o link: anote a divergência.
- Não altere texto reproduzido de fonte oficial, nem URLs citadas dentro desse texto. Corrija só metadados, links e defeitos de codificação comprovados.

## Erros e correções

- Todo erro confirmado precisa de `fonte_url` (onde o dado correto foi conferido) e de evidência, como status HTTP, SHA-256, trecho da fonte ou saída do `scripts/checar.py`. Sem isso, o erro não está confirmado.
- Corrija o erro e acrescente a regressão ao `scripts/checar.py`, para que a CI pegue a reincidência.
- Antes de abrir o PR, rode `python3 scripts/checar.py`: o resultado precisa ser 0 erros. `--links` testa as URLs dos campos Fonte* e fica fora da CI.
