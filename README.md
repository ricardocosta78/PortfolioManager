# PortfolioManager

Aplicação web em **Flask + SQLAlchemy + yfinance + Chart.js** para gestão de portfólio de ações, análise fundamental e técnica, avaliação de valor intrínseco (DCF), watchlist, comparador, gráficos históricos e alertas de preço.

## Funcionalidades

- **Dashboard:** KPIs globais, gráfico de composição, treemap heatmap de performance, banner de alertas disparados e pesquisa rápida de ticker.
- **Portfólio:** gestão completa de posições (adicionar, editar, vender parcial/total, remover), cotações em tempo real via Yahoo Finance, exportação CSV e **backup/restauro JSON completo**.
- **Análise de Ações:** modelo de scoring (12 critérios), métricas de rentabilidade, rácios de avaliação, saúde financeira (Springate, Zmijewski, Beneish M-Score, Sloan, Tobin Q) e indicadores técnicos (RSI, MACD, SMA 50/200, Kairi).
- **Valor Intrínseco (DCF):** cálculo automático de WACC e projeção de FCF a 5 anos com sliders interativos para cenários.
- **Histórico de Transações:** registo automático e manual de compras/vendas, atividade mensal, resumo por ativo e filtros.
- **Gráfico Histórico:** períodos 1S a 5A, médias móveis MM 50/MM 200 (toggle instantâneo), volume e estatísticas de 52 semanas.
- **Comparador:** comparação lado a lado até 4 ações com gráfico de performance normalizada (1 ano) e métricas visuais.
- **Watchlist & Alertas de Preço:** acompanhamento de ativos com barra de 52 semanas e alertas automáticos por preço-alvo.
- **Autenticação & PWA:** proteção com login (`Flask-Login`), alteração de palavra-passe na interface, menu mobile responsivo e suporte PWA (`manifest.json`).

## Executar localmente

1. Cria e ativa o ambiente virtual (ou executa diretamente `start.bat` no Windows):
   ```bash
   python -m venv venv
   venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. (Opcional) Copia `.env.example` para `.env` e ajusta `SECRET_KEY`, `ADMIN_USER`, `ADMIN_PASS` e `DATABASE_URL`.
3. Inicia a aplicação:
   ```bash
   python app.py
   ```
4. Acede em `http://localhost:5000` (credenciais padrão locais: `admin` / `portfolio2026`, configuráveis por variáveis de ambiente).

## Variáveis de Ambiente

Consulta [.env.example](.env.example):

| Variável | Descrição |
| --- | --- |
| `SECRET_KEY` | Chave secreta Flask para sessões |
| `DATABASE_URL` | URL da base de dados (SQLite local por defeito; PostgreSQL no Render) |
| `ADMIN_USER` | Nome do utilizador inicial |
| `ADMIN_PASS` | Palavra-passe do utilizador inicial |
| `FLASK_DEBUG` | `1` apenas para desenvolvimento local (`0` em produção) |
| `PORT` | Porta HTTP (predefinida `5000`) |

## Deploy no Render

O repositório inclui `render.yaml` e `Procfile` com healthcheck em `/health`.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/ricardocosta78/PortfolioManager)

No Render, define `ADMIN_PASS` e (recomendado para persistência) a `DATABASE_URL` de uma base de dados PostgreSQL.
