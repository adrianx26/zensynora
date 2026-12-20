# Task Timer Integration Summary

> **Release information:** [documentation index](README.md). **Original review:** 2026-10-13. Commands use the installed `zensynora` CLI (`python cli.py …` from the source folder is equivalent).

## Overview
The deployment orchestrator with a configurable maximum (default 600 s since
2026-10-23; it was a fixed 300 s before) has been integrated into the existing
MyClaw/Zensynora application.

> **2026-10-23:** the maximum comes from `timeouts.task_seconds` in the settings
> (default **600**, allowed 60–7200; Web UI → Settings → Features → *Timeouts &
> memory* → *Longest an agent may work on one message (s)*). It is read each time
> a task starts. A job sets `TASK_MAX_SECONDS` (its own *Timeout* + 30 s) so the
> task timer never stops a job before the job's timeout does. The 60/120/180/240 s
> progress messages are unchanged.

## Files Added/Modified

### New Files:
1. **`myclaw/task_timer.py`** - Core task timer orchestrator
   - `TaskTimerOrchestrator` - Manages task timing and thresholds
   - `TaskThresholdConfig` - Configuration for timeouts and messages
   - `TaskStatus` - Enum for task states
   - `StatusUpdate` - Status update data structure
   - `Colors` - Console color codes

### Modified Files:
1. **`myclaw/agent.py`**
   - Added task timer import
   - Timer starts when `think()` is called
   - Step progress tracking at key points
   - Timer completion on success/failure
   - Status updates printed to console

2. **`myclaw/__init__.py`**
   - Updated version to 0.3.0
   - Exported task timer classes
   - Added documentation

## Timer Behavior

### Thresholds:
- **60s**: "Working on it, please wait..."
- **120s**: Progress update with current step name
- **180s**: Diagnostic analysis with potential bottlenecks
- **240s**: Timeout warning with user options (wait/cancel/alternative)
- **max (`timeouts.task_seconds`, default 600 s; was 300 s)**: Task marked as FAILED, comprehensive logging

### Step Tracking:
1. `memory_loading` - Loading conversation history
2. `building_prompt` - Building system prompt with context
3. `llm_call` - Calling LLM provider
4. `executing_tools` - Executing tools (if needed)
5. `generating_response` - Final response generation

### Logs:
- Failure logs stored in `~/.myclaw/task_logs/`
- JSON format with task details, timing, errors
- Structured logging via Python logging module

## Usage

The timer starts automatically when `agent.think()` is called:

```python
from myclaw.agent import Agent
from myclaw.config import load_config

config = load_config()
agent = Agent(config)

# Timer starts automatically
response = await agent.think("Your question here")
```

### Console Output Example:
```
[12:34:56] [60.0s] [THRESHOLD: 60s]
  Step: building_prompt
  Working on it, please wait...

[12:35:45] [120.0s] [THRESHOLD: 120s]
  Step: llm_call
  Still processing your request... Currently on step: llm_call
```

### Failure output at the maximum (example with the old 300 s limit):
```
======================================================================
TASK FAILED: Maximum time limit (300s) reached. The task could not be completed.
======================================================================

Task ID: task_user_abc123_1234567890
Duration: 300.0 seconds
Status: FAILED (TIMEOUT)

The task could not be completed within the maximum allowed time.
This may be due to:
  - Complex processing requirements
  - External service delays
  - Network connectivity issues
  - Resource constraints

Please try again with:
  - A simpler or more specific question
  - Breaking the task into smaller parts
  - Checking system resources and connectivity
```

## Configuration

To customize thresholds:

```python
from myclaw import get_task_timer_orchestrator, TaskThresholdConfig

config = TaskThresholdConfig(
    threshold_60s=60,
    threshold_120s=120,
    threshold_180s=180,
    threshold_240s=240,
    max_timeout=600,
    verbose_logging=True
)

orchestrator = get_task_timer_orchestrator(config)
```

Since 2026-10-23 `max_timeout` is replaced at every task start by
`configured_max_timeout()`: the job's `TASK_MAX_SECONDS` when set, otherwise
`timeouts.task_seconds` from the settings. Change the maximum there, not in code:

```json
"timeouts": {"task_seconds": 900}
```

```python
from myclaw.task_timer import TASK_MAX_SECONDS
token = TASK_MAX_SECONDS.set(1800)   # this task may run 30 minutes
try:
    await agent.think(prompt)
finally:
    TASK_MAX_SECONDS.reset(token)
```

## Error Handling

The timer handles various error scenarios:
- **Transient errors**: Auto-retry with exponential backoff
- **Fatal errors**: Immediate task failure
- **Timeout errors**: Task marked as failed, comprehensive logging
- **User cancellation**: Task stopped, resources cleaned up

## Testing

Run the CLI to test:
```bash
python cli.py agent
```

Type a question and observe the timer outputs at each threshold.

## Architecture

```
User Question
     ↓
Agent.think() called
     ↓
Task Timer Started (timeouts.task_seconds max, default 600s)
     ↓
Step 1: Memory Loading
     ↓
Step 2: Knowledge Search
     ↓
Step 3: Build Prompt
     ↓
Step 4: LLM Call ← 60s, 120s, 180s, 240s updates
     ↓
Step 5: Tools (if needed)
     ↓
Response Generated
     ↓
Timer Complete
```

## Future Enhancements

Potential improvements:
1. WebSocket integration for real-time status updates
2. Database persistence for task history
3. Metrics collection for average task duration
4. Adaptive timeout based on question complexity
5. Integration with external monitoring (Prometheus, etc.)
