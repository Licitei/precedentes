#!/usr/bin/env python3
"""Checagem estrutural do acervo de precedentes (somente biblioteca padrão).

Uso:
    python3 scripts/checar.py              # checa tudo e imprime a contagem
    python3 scripts/checar.py --escrever   # regrava totais e tabela por órgão
    python3 scripts/checar.py --links      # também testa as URLs dos campos Fonte*
    python3 scripts/checar.py --indice     # regrava indice.jsonl.gz
    python3 scripts/checar.py --conferir   # falha se indice.jsonl.gz divergir das fichas

Regra de contagem (a mesma do README): conta-se cada ficha .md em tribunais/
com o campo de lista "- **Identificador:**", excluídas as que trazem
"Registro relacionado" ou "Identificador de suporte". Órgão é o primeiro
diretório abaixo de tribunais/ com pelo menos uma ficha contada.

Falhas (código de saída 1):
  - Identificador repetido ou diferente do nome do arquivo;
  - totais de README.md, COBERTURA.md e tribunais/README.md diferentes da
    contagem, ou tabela por órgão divergente;
  - destino de link com dois esquemas (http://https://, URLs coladas), salvo
    quando a segunda URL é valor de parâmetro de query (=https://...) ou o
    destino é do web.archive.org;
  - mojibake típico de UTF-8 decodificado duas vezes, fora das seções
    "Texto adicional literal do cadastro" (lixo cadastral já declarado);
  - caractere U+FFFD;
  - link para pge.pr.gov.br no caminho antigo sites/default/arquivos_restritos.
Índice (indice.jsonl.gz): uma linha JSON por ficha contada, ordenada por id,
com id, caminho, orgao {sigla da pasta, nome do campo "Órgão"}, especie
("Espécie"), situacao ("Situação na fonte" ou "Situação atribuída ao
catálogo"), fonte_url (primeira URL de "Fonte do catálogo" ou "Fonte"),
documentos ({data, url, sha256} de cada seção "## Documento publicado em
DD/MM/AAAA": primeira URL e primeiro SHA-256 da seção) e sha256 do .md.
Valores literais da primeira ocorrência do campo; campo ausente fica null.

Avisos (não falham): ficha contada sem nenhum link http(s) nem link relativo
para documento de apoio.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import random
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
TRIBUNAIS = RAIZ / "tribunais"

RE_ID = re.compile(r"^- \*\*Identificador:\*\*\s*`?([^`\s]+)`?", re.M)
RE_EXCLUI = re.compile(r"\*\*(Registro relacionado|Identificador de suporte)")
RE_LINK = re.compile(r"\]\(\s*<?([^)\s>]+)")
RE_ESQUEMA = re.compile(r"https?:/", re.I)
# Caminho antigo da PGE/PR: responde 404; o atual é /sites/pge/ (mesmos PDFs).
# Outros hosts (ex. mppr.mp.br) usam o mesmo caminho e continuam válidos.
RE_PGEPR_ANTIGO = re.compile(r"^https?://(www\.)?pge\.pr\.gov\.br/sites/default/arquivos_restritos/", re.I)
RE_MOJIBAKE = re.compile(r"Ãƒ|Ã¡|Ã§|Ã£|Ãº|Â[º°ª]")
RE_SECAO_LITERAL = re.compile(r"^#+ Texto adicional literal do cadastro\s*$")
RE_HTTP = re.compile(r"https?://", re.I)
RE_REL = re.compile(r"\]\(\s*<?((?!https?:|#|mailto:)[^)\s>]+)")
RE_FONTE = re.compile(r"^\s*- \*\*Fonte[^*]*\*\*(.*)$", re.M)
RE_URL = re.compile(r"https?://[^\s)<>\"\]]+")
INDICE = RAIZ / "indice.jsonl.gz"
RE_DOC = re.compile(r"^## Documento publicado em (\d{2})/(\d{2})/(\d{4})\s*$(.*?)(?=^## |\Z)", re.M | re.S)
RE_SHA = re.compile(r"\b[0-9a-fA-F]{64}\b")


def br(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def rel(p: Path) -> str:
    return p.relative_to(RAIZ).as_posix()


def destino_quebrado(dest: str) -> bool:
    if "web.archive.org/" in dest.lower():
        return False
    for m in RE_ESQUEMA.finditer(dest):
        if m.start() == 0:
            continue
        if dest[m.start() - 1] != "=":
            return True
    return False


def campo(texto: str, *rotulos: str) -> str | None:
    """Valor literal da primeira linha "- **Rótulo:** valor" (primeiro rótulo presente)."""
    for rotulo in rotulos:
        m = re.search(rf"^- \*\*{re.escape(rotulo)}:\*\*[ \t]*(.*?)[ \t]*$", texto, re.M)
        if m:
            return m.group(1)
    return None


def registro(p: Path, ident: str, texto: str, dados: bytes) -> dict:
    fonte = campo(texto, "Fonte do catálogo", "Fonte")
    url = RE_URL.search(fonte) if fonte else None
    docs = []
    for m in RE_DOC.finditer(texto):
        u, h = RE_URL.search(m[4]), RE_SHA.search(m[4])
        docs.append({"data": f"{m[3]}-{m[2]}-{m[1]}", "url": u and u.group(0), "sha256": h and h.group(0)})
    return {
        "id": ident,
        "caminho": rel(p),
        "orgao": {"sigla": p.relative_to(TRIBUNAIS).parts[0], "nome": campo(texto, "Órgão")},
        "especie": campo(texto, "Espécie"),
        "situacao": campo(texto, "Situação na fonte", "Situação atribuída ao catálogo"),
        "fonte_url": url and url.group(0),
        "documentos": docs or None,
        "sha256": hashlib.sha256(dados).hexdigest(),
    }


def fora_de_secao_literal(texto: str):
    """Gera (n_linha, linha) fora das seções de texto cadastral literal."""
    literal = False
    for i, linha in enumerate(texto.split("\n"), 1):
        if linha.startswith("#"):
            literal = bool(RE_SECAO_LITERAL.match(linha))
            continue
        if not literal:
            yield i, linha


class Resultado:
    def __init__(self) -> None:
        self.erros: list[str] = []
        self.avisos: list[str] = []
        self.por_orgao: Counter[str] = Counter()
        self.ids: dict[str, str] = {}
        self.repetidos = 0
        self.nome_diferente = 0
        self.fontes: dict[str, list[str]] = defaultdict(list)
        self.dirs: set[str] = set()
        self.sem_http: dict[str, set[str]] = {}
        self.fichas: set[str] = set()
        self.registros: dict[str, dict] = {}

    def erro(self, msg: str) -> None:
        self.erros.append(msg)

    def aviso(self, msg: str) -> None:
        self.avisos.append(msg)


def varrer(com_indice: bool = False) -> Resultado:
    r = Resultado()
    r.dirs = {p.name for p in TRIBUNAIS.iterdir() if p.is_dir()}
    for raiz, dirs, arquivos in os.walk(TRIBUNAIS):
        dirs.sort()
        for nome in sorted(arquivos):
            if not nome.endswith(".md"):
                continue
            p = Path(raiz) / nome
            dados = p.read_bytes()
            try:
                texto = dados.decode("utf-8")
            except UnicodeDecodeError as e:
                r.erro(f"{rel(p)}: não é UTF-8 válido ({e})")
                texto = dados.decode("utf-8", "replace")

            if "�" in texto:
                n = texto[: texto.index("�")].count("\n") + 1
                r.erro(f"{rel(p)}:{n}: caractere U+FFFD")

            for n, linha in fora_de_secao_literal(texto):
                m = RE_MOJIBAKE.search(linha)
                if m:
                    r.erro(f"{rel(p)}:{n}: mojibake {m.group(0)!r}")

            for m in RE_LINK.finditer(texto):
                if destino_quebrado(m.group(1)):
                    n = texto.count("\n", 0, m.start()) + 1
                    r.erro(f"{rel(p)}:{n}: destino de link com dois esquemas: {m.group(1)[:120]}")
                if RE_PGEPR_ANTIGO.match(m.group(1)):
                    n = texto.count("\n", 0, m.start()) + 1
                    r.erro(f"{rel(p)}:{n}: link da PGE/PR no caminho antigo sites/default/arquivos_restritos (use sites/pge): {m.group(1)[:120]}")

            m = RE_ID.search(texto)
            if not m or RE_EXCLUI.search(texto) or p.parent == TRIBUNAIS:
                continue
            ident = m.group(1)
            r.fichas.add(os.path.normpath(p))
            orgao = p.relative_to(TRIBUNAIS).parts[0]
            r.por_orgao[orgao] += 1
            if ident in r.ids:
                r.repetidos += 1
                r.erro(f"{rel(p)}: Identificador `{ident}` repetido (já em {r.ids[ident]})")
            else:
                r.ids[ident] = rel(p)
                if com_indice:
                    r.registros[ident] = registro(p, ident, texto, dados)
            if ident != nome[:-3]:
                r.nome_diferente += 1
                r.erro(f"{rel(p)}: Identificador `{ident}` diferente do nome do arquivo")
            if not RE_HTTP.search(texto):
                # (alvo, está num campo Fonte*)
                linhas_fonte = {fm.group(0) for fm in RE_FONTE.finditer(texto)}
                alvos = set()
                for linha in texto.split("\n"):
                    for alvo in RE_REL.findall(linha):
                        alvo = urllib.parse.unquote(alvo.split("#", 1)[0])
                        if alvo:
                            alvos.add((os.path.normpath(Path(raiz) / alvo), linha in linhas_fonte))
                r.sem_http[rel(p)] = alvos
            for fm in RE_FONTE.finditer(texto):
                for u in RE_URL.findall(fm.group(1)):
                    r.fontes[u.rstrip(".,;")].append(rel(p))
    # Sem http(s), a ficha precisa de link relativo para arquivo existente que
    # seja documento de apoio: qualquer alvo citado num campo Fonte*, ou, fora
    # deles, um arquivo que não seja outra ficha contada.
    for ficha, alvos in sorted(r.sem_http.items()):
        apoio = [a for a, em_fonte in alvos if os.path.exists(a) and (em_fonte or a not in r.fichas)]
        if not apoio:
            r.aviso(f"{ficha}: ficha sem link http(s) nem link relativo para documento de apoio")
    return r


# --- Totais nos documentos -------------------------------------------------

RE_TOTAL_README = re.compile(
    r"(Recontagem estrutural de )(\d{2}/\d{2}/\d{4})(: )([\d.]+)( IDs únicos em )(\d+)( órgãos)"
)
RE_TOTAL_COBERTURA = re.compile(
    r"(Última recontagem estrutural integral: )([\d.]+)( IDs únicos em )(\d+)( órgãos, sem duplicatas \()(\d{2}/\d{2}/\d{4})(\))"
)
TABELA_INICIO = "| Órgão | Identidades registradas |"
RE_SEM_FICHAS = re.compile(r"^Diretórios sem ficha contada:.*$", re.M)


def tabela(r: Resultado) -> str:
    linhas = [TABELA_INICIO, "| --- | ---: |"]
    for org in sorted(r.por_orgao):
        linhas.append(f"| [{org}]({org}/) | {br(r.por_orgao[org])} |")
    linhas.append(f"| **Total** | **{br(sum(r.por_orgao.values()))}** |")
    return "\n".join(linhas)


def sem_fichas(r: Resultado) -> str:
    vazios = sorted(r.dirs - set(r.por_orgao))
    return "Diretórios sem ficha contada: " + (", ".join(f"`{d}`" for d in vazios) if vazios else "nenhum") + "."


def bloco_tabela(texto: str) -> tuple[int, int]:
    i = texto.index(TABELA_INICIO)
    j = i
    linhas = texto[i:].split("\n")
    k = 0
    while k < len(linhas) and linhas[k].startswith("|"):
        k += 1
    j = i + len("\n".join(linhas[:k]))
    return i, j


def checar_documentos(r: Resultado, escrever: bool, data: str) -> None:
    total, orgaos = sum(r.por_orgao.values()), len(r.por_orgao)

    for caminho in (RAIZ / "README.md", TRIBUNAIS / "README.md"):
        texto = caminho.read_text(encoding="utf-8")
        m = RE_TOTAL_README.search(texto)
        if not m:
            r.erro(f"{rel(caminho)}: frase 'Recontagem estrutural de DD/MM/AAAA: N IDs únicos em N órgãos' não encontrada")
            continue
        if escrever:
            texto = RE_TOTAL_README.sub(
                lambda m: f"{m[1]}{data}{m[3]}{br(total)}{m[5]}{orgaos}{m[7]}", texto, count=1
            )
        elif (m[4], int(m[6])) != (br(total), orgaos):
            r.erro(f"{rel(caminho)}: diz {m[4]} IDs em {m[6]} órgãos; contagem dá {br(total)} em {orgaos}")
        if caminho.parent == TRIBUNAIS:
            i, j = bloco_tabela(texto)
            esperado = tabela(r)
            nota = sem_fichas(r)
            if escrever:
                texto = texto[:i] + esperado + texto[j:]
                if RE_SEM_FICHAS.search(texto):
                    texto = RE_SEM_FICHAS.sub(nota, texto)
                else:
                    i, j = bloco_tabela(texto)
                    texto = texto[:j] + "\n\n" + nota + texto[j:]
            else:
                if texto[i:j] != esperado:
                    r.erro(f"{rel(caminho)}: tabela por órgão diverge da contagem (rode --escrever)")
                if nota not in texto:
                    r.erro(f"{rel(caminho)}: lista de diretórios sem ficha desatualizada (rode --escrever)")
        if escrever:
            caminho.write_text(texto, encoding="utf-8")

    caminho = RAIZ / "COBERTURA.md"
    texto = caminho.read_text(encoding="utf-8")
    m = RE_TOTAL_COBERTURA.search(texto)
    if not m:
        r.erro("COBERTURA.md: frase 'Última recontagem estrutural integral: ...' não encontrada")
    elif escrever:
        texto = RE_TOTAL_COBERTURA.sub(
            lambda m: f"{m[1]}{br(total)}{m[3]}{orgaos}{m[5]}{data}{m[7]}", texto, count=1
        )
        caminho.write_text(texto, encoding="utf-8")
    elif (m[2], int(m[4])) != (br(total), orgaos):
        r.erro(f"COBERTURA.md: diz {m[2]} IDs em {m[4]} órgãos; contagem dá {br(total)} em {orgaos}")


# --- Índice -----------------------------------------------------------------

def linhas_indice(r: Resultado) -> bytes:
    return b"".join(
        json.dumps(r.registros[i], ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        for i in sorted(r.registros)
    )


def indice(r: Resultado, escrever: bool) -> None:
    """Regrava o índice se pedido; em seguida confere o versionado contra as fichas."""
    esperado = linhas_indice(r)
    if escrever:
        buf = io.BytesIO()
        with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
            gz.write(esperado)
        INDICE.write_bytes(buf.getvalue())
    if not INDICE.exists():
        r.erro(f"{rel(INDICE)} não existe (rode --indice)")
        return
    try:
        atual = gzip.decompress(INDICE.read_bytes())
    except (OSError, EOFError) as e:
        r.erro(f"{rel(INDICE)}: gzip inválido ({e}; rode --indice)")
        return
    if atual != esperado:
        r.erro(f"{rel(INDICE)} diverge das fichas (rode --indice)")
        return
    linhas = [json.loads(l) for l in atual.splitlines()]
    total, orgaos = sum(r.por_orgao.values()), len(r.por_orgao)
    n_orgaos = len({l["orgao"]["sigla"] for l in linhas})
    if (len(linhas), n_orgaos) != (total, orgaos):
        r.erro(f"{rel(INDICE)}: {br(len(linhas))} linhas em {n_orgaos} órgãos; contagem dá {br(total)} em {orgaos}")


# --- Links (opcional) -------------------------------------------------------

def testar(url: str, timeout: float) -> tuple[str, str]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; checagem-acervo-precedentes)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(1024)
            return url, str(resp.status)
    except urllib.error.HTTPError as e:
        return url, str(e.code)
    except Exception as e:  # noqa: BLE001 - relatório, não controle de fluxo
        return url, f"erro: {type(e).__name__}"


def checar_links(r: Resultado, amostra: int | None, timeout: float, paralelo: int) -> int:
    urls = sorted(r.fontes)
    if amostra and amostra < len(urls):
        urls = random.Random(0).sample(urls, amostra)
    print(f"Testando {len(urls)} URLs de campos Fonte*...", file=sys.stderr)
    falhas = 0
    with concurrent.futures.ThreadPoolExecutor(paralelo) as ex:
        for url, status in ex.map(lambda u: testar(u, timeout), urls):
            if status in ("404", "410") or status.startswith("erro"):
                falhas += 1
                exemplos = r.fontes[url]
                print(f"LINK {status}: {url} ({len(exemplos)} ficha(s), ex. {exemplos[0]})")
    print(f"Links com falha: {falhas} de {len(urls)}")
    return falhas


def autoteste() -> None:
    """Casos reais da auditoria de 09/12/2026."""
    quebrados = [
        "http://https://pje.trt3.jus.br/consultaprocessual/captcha/detalhe-processo/0010099-83.2024.5.03.0000/2",
        "http:///https://pje.trt7.jus.br/consultaprocessual/detalhe-processo/0001653-46.2025.5.07.0000/2#5ac0d00",
        "http://htthttps://pje.tst.jus.br/consultaprocessual/detalhe-processo/0020617-54.2023.5.04.0384/3#5f6c1c8",
        "https://pje.trt18.jus.br/x/2#7634070https://pje.trt18.jus.br/x/2#7634070",
        "https://jurisconsult.tjma.jus.br/#/sg-public-search-process-list-number,https://sistemas3.tjma.jus.br/a.mtw",
        "https://pje2.tjma.jus.br/a.seam?idProcesso=33751&aba=,https://pje2.tjma.jus.br/a.seam?idProcesso=39140&aba=",
        "https://www.planalto.gov.br/ccivil_03/leis/l8443.htmhttps:/www.planalto.gov.br/ccivil_03/leis/l8443.htm",
    ]
    validos = [
        "https://twitter.com/share?text=x&url=https://www.gov.br/a",
        "http://gemini.stf.gov.br/cgi-bin/nph-brs?d=ADIN&u=http://www.stf.gov.br/Processos/adi.asp",
        "https://web.archive.org/web/20230227214551/https://www.mpf.mp.br/go/x/view",
        "https://example.org/viewer?file=https://example.org/a.pdf",
        "https://pje.trt3.jus.br/consultaprocessual/detalhe-processo/0010099-83.2024.5.03.0000/2",
    ]
    for d in quebrados:
        assert destino_quebrado(d), d
    for d in validos:
        assert not destino_quebrado(d), d
    assert RE_PGEPR_ANTIGO.match("https://www.pge.pr.gov.br/sites/default/arquivos_restritos/files/documento/2025-09/a.pdf")
    assert not RE_PGEPR_ANTIGO.match("https://www.pge.pr.gov.br/sites/pge/files/documento/2025-09/a.pdf")
    assert not RE_PGEPR_ANTIGO.match("https://mppr.mp.br/sites/default/arquivos_restritos/files/documento/2026-11/s.pdf")
    for s in ["ADVOCACIA-GERAL DA UNIÃƒO NÂº 025", "AprovaÃ§Ã£o", "anÃ¡lise", "SaÃºde", "4Âª Turma", "NÂ° 1"]:
        assert RE_MOJIBAKE.search(s), s
    for s in ["UNIÃO Nº 025", "Aprovação", "análise", "Saúde", "4ª Turma"]:
        assert not RE_MOJIBAKE.search(s), s
    literal = "### Texto adicional literal do cadastro\n\n    dornÃºIAÇEU\n\n## Outra\n\nSaÃºde"
    assert [n for n, l in fora_de_secao_literal(literal) if RE_MOJIBAKE.search(l)] == [7]
    ficha = ("- **Órgão:** Comissão Mista\n- **Fonte:** [A](https://a.gov.br/x) · [B](https://b.gov.br)\n"
             "## Documento publicado em 27/01/2015\n\n[PDF](https://a.gov.br/s.pdf) — SHA-256 `" + "f" * 64 + "`.\n"
             "### Página\n\n## Conferência\n\n" + "e" * 64)
    reg = registro(TRIBUNAIS / "CMRI/sum/x.md", "x", ficha, b"")
    assert (reg["orgao"]["nome"], reg["especie"], reg["fonte_url"]) == ("Comissão Mista", None, "https://a.gov.br/x"), reg
    assert reg["documentos"] == [{"data": "2015-01-27", "url": "https://a.gov.br/s.pdf", "sha256": "f" * 64}], reg
    assert RE_TOTAL_README.search("Recontagem estrutural de 09/12/2026: 94.871 IDs únicos em 261 órgãos")
    print("autoteste: ok")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--escrever", action="store_true", help="regrava totais e tabela por órgão")
    ap.add_argument("--data", default=dt.date.today().strftime("%d/%m/%Y"), help="data da recontagem para --escrever")
    ap.add_argument("--indice", action="store_true", help="regrava indice.jsonl.gz")
    ap.add_argument("--conferir", action="store_true", help="falha se indice.jsonl.gz divergir das fichas")
    ap.add_argument("--links", action="store_true", help="testa as URLs dos campos Fonte* (rede)")
    ap.add_argument("--amostra", type=int, help="com --links, testa só N URLs sorteadas")
    ap.add_argument("--timeout", type=float, default=30)
    ap.add_argument("--paralelo", type=int, default=8)
    ap.add_argument("--avisos", action="store_true", help="lista todos os avisos")
    ap.add_argument("--autoteste", action="store_true", help="só roda os testes dos detectores")
    a = ap.parse_args()

    autoteste()
    if a.autoteste:
        return 0

    r = varrer(a.indice or a.conferir)
    checar_documentos(r, a.escrever, a.data)
    if a.indice or a.conferir:
        indice(r, a.indice)

    total = sum(r.por_orgao.values())
    print(f"Contagem: {br(total)} IDs únicos em {len(r.por_orgao)} órgãos; "
          f"{r.repetidos} IDs repetidos; {r.nome_diferente} IDs diferentes do nome do arquivo.")
    for e in r.erros:
        print(f"ERRO {e}")
    for w in r.avisos if a.avisos else r.avisos[:20]:
        print(f"AVISO {w}")
    if len(r.avisos) > 20 and not a.avisos:
        print(f"AVISO ... mais {len(r.avisos) - 20} (use --avisos)")
    falhas_links = checar_links(r, a.amostra, a.timeout, a.paralelo) if a.links else 0
    print(f"{len(r.erros)} erro(s), {len(r.avisos)} aviso(s).")
    return 1 if r.erros or falhas_links else 0


if __name__ == "__main__":
    sys.exit(main())
