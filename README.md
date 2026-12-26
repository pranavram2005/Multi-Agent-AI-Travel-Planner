# Multi-Agent AI Travel Planner

Tell it where you want to go, how many days you have, and how much you want to spend. Three AI agents then work one after another to hand you a finished day-by-day itinerary.

The interesting part isn't that an LLM writes a travel plan — anything can do that. It's that the plan gets **checked** before you see it. One agent writes it, a second one argues with the budget, and a third adds the local advice the first two missed.

## How it works

The pipeline is a small [LangGraph](https://langchain-ai.github.io/langgraph/) state machine. Each agent reads the shared trip state, adds its piece, and passes it on:

```
          you: destination, days, budget, interests
                          |
                          v
   [ planner ]  ->  writes a day-by-day itinerary
                          |
                          v
   [ budget   ]  ->  checks the cost actually fits, flags it if not
                          |
                          v
   [ recommender ] ->  adds local tips, food, what to watch out for
                          |
                          v
            finished plan + photos for each activity
```

**Why three agents instead of one big prompt?** Because one prompt that has to plan *and* budget *and* advise does all three badly. Splitting them means each agent has one job and one output schema, and a bad answer gets caught at the next hop instead of landing in your itinerary.

## The part I had to fight

LLMs are bad at returning clean JSON. They wrap it in markdown fences, add commentary before it, or truncate mid-object. So there's a `safe_json_parse` helper that strips code fences, finds the outermost `{...}`, retries, and falls back to a safe default rather than crashing the request.

On top of that, `validate_trip_plan` checks the planner's output against the real constraints — right number of days, costs inside the budget — before the budget agent ever sees it. If the structure is wrong, it gets regenerated instead of passed along broken.

That validation-between-hops bit is most of the actual engineering here.

## Tech

- **Backend** — FastAPI
- **Agent pipeline** — LangGraph (`StateGraph`, compiled to `trip_graph`)
- **LLM** — `gpt-oss-120b` via HuggingFace's OpenAI-compatible router
- **Database** — SQLAlchemy + SQLite, for saved trips and contact messages
- **Images** — Unsplash API, one photo per activity

## API

| Method | Route | What it does |
|---|---|---|
| `POST` | `/plan-trip/` | Runs the full 3-agent pipeline and returns a plan |
| `GET` | `/saved-trips/` | Lists every saved trip |
| `GET` | `/saved-trips/{trip_id}` | Fetches one saved trip |
| `DELETE` | `/saved-trips/{trip_id}` | Deletes a saved trip |
| `POST` | `/contact/` | Stores a contact message |
| `GET` | `/generate-image/` | Fetches an Unsplash image for a prompt |
| `GET` | `/health` | Health check |

## Running it

You need Python 3.11+ and two free API keys.

```bash
cd backend
pip install -r requirements.txt
```

Create a `.env` file in `backend/`:

```
HF_TOKEN=your_huggingface_token
UNSPLASH_API_KEY=your_unsplash_access_key
```

Then start it:

```bash
uvicorn main:app --reload
```

The API comes up on `http://localhost:8000` — interactive docs at `/docs`. CORS is set up for a React frontend on port 3000.

## Honest limitations

- The agents run in a **fixed line** — planner, then budget, then recommender. The budget agent reports a problem but can't send the plan back to be rewritten. A loop back to the planner is the obvious next step.
- There's no retrieval, so prices and opening hours come from whatever the model remembers. Treat the budget check as a sanity check, not a quote.
- `travel_agent.db` is committed to the repo for convenience. Delete it if you want a clean start.
- The LLM call isn't streamed, so a long itinerary takes a while before anything appears.

## Docs

- [`ABSTRACT.md`](ABSTRACT.md) — short write-up of the problem and approach
- [`DOCUMENTATION.md`](DOCUMENTATION.md) — fuller notes
