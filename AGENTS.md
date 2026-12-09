# AGENTS.md: контекст для `agent-orchestrator`

Мост подключается к выбранной ведущей программе через MCP и передаёт ограниченные задачи другим локальным кодовым агентам.

## Запуск / сборка / проверки

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q src
```

Для локальной проверки протокола запусти `python3 src/agent_orchestrator.py`; сервер читает по одному сообщению JSON-RPC в строке из стандартного ввода.

## Структура

| Путь | Содержимое |
| --- | --- |
| `src/agent_orchestrator.py` | MCP-сервер и запуск дочерних CLI. |
| `tests/` | Проверки протокола, сборки команд и валидации. |
| `docs/` | Архитектура и инструкции. |
| `.github/workflows/` | Проверки проекта и контроль house-style. |

## Persistent implementation workflow

When Codex leads, define acceptance checks and delegate substantial implementation to Claude Code. Use the same task ID for review and corrections. Inspect the worktree diff, run the relevant tests there and approve the reviewed snapshot. The bundled [orchestration skill](skills/agent-orchestration/SKILL.md) describes the MCP operations and stopping conditions.

Integrate only on an explicit request naming the intended local branch. Supply the reviewed snapshot and expected target commit to `integrate_task`. Use `cleanup_task` when removal is requested after integration. Both operations preserve the task's audit history.

## Подводные камни

- `agy --print` принимает задачу как значение флага; передавай её как `--print=<текст>` после режима.
- Рабочая копия Git отделяет обычные изменения, но не является системной песочницей. Используй штатные настройки разрешений CLI.
- Рабочая копия создаётся от текущего `HEAD`; незакоммиченные изменения исходного проекта туда не копируются.
- Каталог агентов и профили моделей загружаются из `~/.config/agent-orchestrator/config.json` при запуске MCP-сервера.
- Не публикуй настройки программ, ключи, журналы, токены и личные данные.

## Стиль и ограничения безопасности

- Комментарии объясняют причину решения, а не пересказывают код.
- Эмодзи запрещены во всех файлах.
- Не добавляй зависимости без объяснения причины.
- Не меняй права доступа и не объединяй ветки автоматически.
- Сохраняй исходную ветку пользователя: реализация всегда идёт в отдельной ветке.
