# AgentForge

**A team of agents that has to show its evidence.**  
SEED Global Hackathon 2026 · Track: *Chain of Command*

## Setup (Local Python 3.12.x)

```powershell
cd C:\Projects\agentforge
python -m venv .venv
.\.venv\Scripts\pip install -e .[dev]
copy .env.example .env
```

### Run Local MCP Server

```powershell
.\.venv\Scripts\uvicorn agentforge.main:app --app-dir src --host 127.0.0.1 --port 8000
```
