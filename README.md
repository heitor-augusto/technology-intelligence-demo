# Technology Intelligence

Você manda um link de vídeo ou publicação pelo Telegram. O sistema baixa o conteúdo, transcreve o áudio, lê o texto das imagens, identifica a tecnologia citada e cria uma ficha com uma sugestão de prioridade.

A transcrição, a leitura das imagens e a classificação rodam no próprio computador, com modelos de IA locais.

> Esta é a versão de demonstração, com o código real e fichas de exemplo. O catálogo completo tem mais de 340 tecnologias e fica em um repositório privado.

## O problema

Todo dia aparecem ferramentas novas de IA em vídeos curtos. Salvar o link não resolve, porque depois ninguém lembra o que era nem se valia a pena. Aqui cada link vira uma ficha que dá para buscar, comparar e priorizar.

## Como funciona

```mermaid
flowchart LR
  link["Link no Telegram"] --> baixar["Baixar<br/>yt-dlp"]
  baixar --> audio["Transcrever<br/>Faster-Whisper"]
  baixar --> imagem["Ler imagens<br/>modelo de visão"]
  audio --> tipo{"Qual é o assunto?"}
  imagem --> tipo
  tipo -->|tecnologia| ficha["Criar ficha<br/>e sugerir prioridade"]
  tipo -->|filme, receita, compra...| caixa["Caixa de entrada<br/>do assunto"]
  ficha --> catalogo[("Catálogo<br/>JSON e Markdown")]
  catalogo --> decisao["Eu confirmo ou mudo<br/>a prioridade no Telegram"]
```

- **Sem ficha repetida.** O sistema compara o link, o nome e o significado da descrição antes de criar uma ficha nova.
- **A decisão é da pessoa.** O modelo dá notas de encaixe, custo, novidade e risco. A prioridade escolhida no Telegram sempre vale mais.
- **Retoma de onde parou.** A fila fica em SQLite. Se algo falhar, o processamento continua da última etapa.
- **Desconfia do vídeo.** O que não foi confirmado fica na ficha como "alegação a verificar".

Veja o resultado: [índice do catálogo](catalogo/INDEX.md), [ficha do MarkItDown](tecnologias/TI-0002.md) e [ficha do Ollama](tecnologias/TI-0003.md). Os links dos vídeos foram retirados dos exemplos. O texto das fichas foi escrito pelos modelos locais e pode conter erros, porque ele repete o que o vídeo afirmou.

## Tecnologias

Python, SQLite, Ollama (modelos de linguagem, visão e busca por significado), Faster-Whisper, yt-dlp, FFmpeg, API do Telegram e pytest.

## Como testar

Os testes não precisam de internet, placa de vídeo nem modelos instalados:

```bash
python -m venv .venv
source .venv/bin/activate        # no Windows: .venv\Scripts\activate
python -m pip install -e scripts/ti pytest
python -m pytest -q scripts/ti/tests
```

São 220 testes.

## Como rodar

O uso completo foi feito para o meu computador: Windows, placa de vídeo com 16 GB, Ollama, FFmpeg e Faster-Whisper XXL.

```powershell
python -m ti processar 'URL' --seco
```

O modo `--seco` guarda o resultado em uma pasta de trabalho, sem alterar o catálogo. As variáveis `TI_OLLAMA_URL`, `TI_WHISPER_EXE`, `TI_WHISPER_MODELS` e `TI_EVIDENCIAS` ajustam os caminhos. O bot do Telegram lê o token de um arquivo criptografado do Windows, fora do repositório.

## Organização do código

| Arquivo em `scripts/ti` | Responsabilidade |
|---|---|
| `bot.py`, `telegram.py` | Conversa no Telegram e fila |
| `pipeline.py` | Ordem das etapas |
| `media.py`, `imagens.py` | Download, áudio e imagens |
| `roteador.py` | Descobrir o assunto do link |
| `ficha.py`, `triagem.py` | Criar a ficha e sugerir a prioridade |
| `catalog.py`, `storage.py` | Catálogo, busca de repetidos e gravação |

## Limitações

- Foi feito para uma pessoa só, com um único chat autorizado.
- Modelos locais erram nomes. Por isso existem o arquivo de apelidos e a revisão manual.
- Depende de sites que mudam sem aviso, como o Instagram. O uso é pessoal, e os vídeos não são publicados.
- A maioria das tecnologias está catalogada e priorizada. Poucas foram testadas na prática.

## Como foi feito

Defini o fluxo, os critérios de prioridade e as regras de classificação, e uso o sistema para decidir o que vale testar. O código foi escrito principalmente por agentes de IA (Claude Code e Codex), sob a minha coordenação.
