from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr
from typing import TypedDict, Optional, Dict, Any, List
from langgraph.graph import StateGraph
import os
import logging
import json
import requests
import urllib.parse
from openai import OpenAI
from dotenv import load_dotenv
from sqlalchemy.orm import Session
from datetime import datetime

from database import get_db, engine
from models import Base, SavedTrip, ContactMessage

# Create database tables
Base.metadata.create_all(bind=engine)

# ---------------------------
# Setup
# ---------------------------
load_dotenv()
logging.basicConfig(level=logging.INFO)

# Verify environment variables
UNSPLASH_API_KEY = os.getenv("UNSPLASH_API_KEY")
if not UNSPLASH_API_KEY:
    logging.error("❌ UNSPLASH_API_KEY not found in environment variables")
else:
    logging.info(f"✅ UNSPLASH_API_KEY loaded successfully (starts with: {UNSPLASH_API_KEY[:4]}...)")

app = FastAPI()

# CORS (React frontend on :3000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# HuggingFace OpenAI-compatible client
client = OpenAI(
    base_url="https://router.huggingface.co/v1",
    api_key=os.environ.get("HF_TOKEN"),
)

def query_llm(prompt: str, max_new_tokens: int = 800, temperature: float = 0.7) -> str:
    logging.info(f"🚀 Sending prompt:\n{prompt[:300]}...")
    response = client.chat.completions.create(
        model="openai/gpt-oss-120b:nebius",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=max_new_tokens,
        temperature=temperature
    )
    return response.choices[0].message.content

def safe_json_parse(raw: str, fallback: dict, retries: int = 1):
    """Try parsing JSON, fallback if fails."""
    logging.info("📝 Raw response from LLM:")
    logging.info(raw[:500] + "..." if len(raw) > 500 else raw)
    
    for _ in range(retries + 1):
        try:
            # Clean up the response
            cleaned = raw.strip()
            
            # Remove any markdown code blocks if present
            if cleaned.startswith("```json"):
                cleaned = cleaned[7:]
            if cleaned.startswith("```"):
                cleaned = cleaned[3:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
            
            # Try to find JSON content between curly braces
            start = cleaned.find('{')
            end = cleaned.rfind('}') + 1
            if start >= 0 and end > start:
                cleaned = cleaned[start:end]
            
            # Parse the cleaned JSON
            parsed = json.loads(cleaned)
            if parsed:
                return parsed
        except json.JSONDecodeError as e:
            logging.error(f"❌ JSON parse failed at position {e.pos}: {e.msg}")
            logging.error(f"Near text: {raw[max(0, e.pos-50):e.pos+50]}")
        except Exception as e:
            logging.error(f"❌ Other error during JSON parsing: {e}")
    
    logging.warning("⚠️ Using fallback response due to parsing failure")
    return fallback


# ---------------------------
# State Schema
# ---------------------------
class TripState(TypedDict, total=False):
    destination: str
    days: int
    budget: int
    interests: str
    plan: Optional[Dict[str, Any]]
    budget_check: Optional[Dict[str, Any]]
    recommendations: Optional[Dict[str, Any]]


# ---------------------------
# Agents
# ---------------------------
def validate_trip_plan(plan: dict, num_days: int, max_budget: int) -> bool:
    """Validate that the trip plan matches the required structure and constraints."""
    try:
        # Check basic structure
        if not isinstance(plan, dict):
            return False
        if "day_wise_plan" not in plan or "cost_estimate" not in plan:
            return False
            
        # Validate day_wise_plan
        day_wise_plan = plan["day_wise_plan"]
        if not isinstance(day_wise_plan, list) or len(day_wise_plan) != num_days:
            return False
            
        # Validate each day
        for day in day_wise_plan:
            if not isinstance(day, dict) or "day" not in day or "activities" not in day:
                return False
            if not isinstance(day["activities"], list):
                return False
            if not (2 <= len(day["activities"]) <= 4):
                return False
            for activity in day["activities"]:
                if not isinstance(activity, dict):
                    return False
                if "name" not in activity or "image_url" not in activity:
                    return False
                    
        # Validate cost_estimate
        cost = plan["cost_estimate"]
        if not isinstance(cost, dict):
            return False
        required_fields = ["flights", "hotel", "food", "transport", "total"]
        if not all(field in cost for field in required_fields):
            return False
        if not all(isinstance(cost[field], (int, float)) for field in required_fields):
            return False
        if cost["total"] > max_budget:
            return False
            
        return True
    except Exception as e:
        logging.error(f"❌ Error validating trip plan: {e}")
        return False

def planner_agent(state: TripState) -> TripState:
    logging.info("🎯 Starting planner agent")
    prompt = f"""You are an expert travel planner AI. Your task is to return ONLY a valid JSON object containing a travel itinerary.

Create a {state['days']}-day trip itinerary for {state['destination']} with budget ${state['budget']} USD.
Interests: {state['interests']}

REQUIREMENTS:
1. Return ONLY the JSON object, no other text
2. Include exactly {state['days']} days in day_wise_plan
3. Each day must have 2-4 activities
4. Keep total cost under ${state['budget']} USD
5. Use empty strings for image_url fields

EXACT JSON STRUCTURE:
{{
  "day_wise_plan": [
    {{
      "day": 1,
      "activities": [
        {{ "name": "Morning City Walk", "image_url": "" }},
        {{ "name": "Local Museum Visit", "image_url": "" }},
        {{ "name": "Evening Food Tour", "image_url": "" }}
      ]
    }}
  ],
  "cost_estimate": {{
    "flights": 500,
    "hotel": 300,
    "food": 200,
    "transport": 100,
    "total": 1100
  }}
}}"""

    # Try to get a valid plan up to 3 times
    for attempt in range(3):
        raw = query_llm(prompt, temperature=0.7 - attempt * 0.2)  # Reduce temperature on retries
        parsed = safe_json_parse(raw, {
            "day_wise_plan": [{
                "day": 1,
                "activities": [
                    {"name": "City tour", "image_url": ""},
                    {"name": "Local food tasting", "image_url": ""}
                ]
            }],
            "cost_estimate": {"flights": 300, "hotel": 200, "food": 150, "transport": 50, "total": 700}
        })
        
        # Validate the plan
        if validate_trip_plan(parsed, state["days"], state["budget"]):
            # Generate images for all activities
            for day in parsed["day_wise_plan"]:
                for activity in day["activities"]:
                    if not activity["image_url"]:
                        logging.info(f"🖼️ Generating image for: {activity['name']}")
                        try:
                            search_query = f"travel {activity['name']} in {state['destination']}"
                            activity["image_url"] = fetch_image(search_query)
                        except Exception as e:
                            logging.error(f"❌ Error generating image for {activity['name']}: {e}")
                            activity["image_url"] = f"https://via.placeholder.com/600x400?text={urllib.parse.quote(f'{activity['name']} in {state['destination']}')}"""
            return {**state, "plan": parsed}
            
    # If we get here, all attempts failed
    logging.error("❌ Failed to generate valid trip plan after 3 attempts")
    return {**state, "plan": parsed}  # Return last attempt


def budget_agent(state: TripState) -> TripState:
    # Calculate total cost from the plan
    total_cost = state["plan"]["cost_estimate"]["total"]
    
    prompt = f"""You are a budget validation agent. Analyze if this trip plan fits within the budget.

Trip total cost: ${total_cost} USD
Budget limit: ${state['budget']} USD
Full plan: {state['plan']}

Return ONLY a JSON object with this exact structure:
{{
  "within_budget": true/false,
  "adjustments": "Brief explanation of budget status or needed changes"
}}"""

    # Try up to 2 times with different temperatures
    for attempt in range(2):
        raw = query_llm(prompt, temperature=0.5 - attempt * 0.2)
        parsed = safe_json_parse(raw, {
            "within_budget": total_cost <= state["budget"],
            "adjustments": f"Total cost (${total_cost}) is {'within' if total_cost <= state['budget'] else 'over'} budget (${state['budget']})"
        })
        
        # Validate response structure
        if isinstance(parsed, dict) and "within_budget" in parsed and "adjustments" in parsed:
            if isinstance(parsed["within_budget"], bool) and isinstance(parsed["adjustments"], str):
                return {**state, "budget_check": parsed}
    
    # If all attempts fail, return a safe fallback
    return {**state, "budget_check": {
        "within_budget": total_cost <= state["budget"],
        "adjustments": f"Budget analysis defaulted to simple comparison: ${total_cost} vs ${state['budget']}"
    }}


def recommender_agent(state: TripState) -> TripState:
    # Extract key information for better recommendations
    destination = state["destination"]
    days = state["days"]
    activities = [
        activity["name"]
        for day in state["plan"]["day_wise_plan"]
        for activity in day["activities"]
    ]
    
    prompt = f"""You are a travel tips agent. Provide specific recommendations for this trip.

Destination: {destination}
Duration: {days} days
Planned activities: {', '.join(activities)}

Return ONLY a JSON object with this exact structure:
{{
  "tips": [
    "Specific tip about transportation or logistics",
    "Specific tip about activities or timing",
    "Specific tip about local customs or practical matters"
  ]
}}"""

    # Try up to 2 times with different temperatures
    for attempt in range(2):
        raw = query_llm(prompt, temperature=0.7 - attempt * 0.2)
        parsed = safe_json_parse(raw, {
            "tips": [
                f"Research transportation options in {destination} before arrival",
                f"Book accommodations in advance as {destination} can get busy",
                "Carry both cash and cards for flexibility"
            ]
        })
        
        # Validate response structure
        if isinstance(parsed, dict) and "tips" in parsed:
            if isinstance(parsed["tips"], list) and len(parsed["tips"]) >= 3:
                if all(isinstance(tip, str) and tip.strip() for tip in parsed["tips"]):
                    return {**state, "recommendations": parsed}
    
    # If all attempts fail, return a safe fallback with destination-specific tips
    return {**state, "recommendations": {
        "tips": [
            f"Research local transportation options in {destination} before your {days}-day trip",
            f"Make advance reservations for popular activities like: {', '.join(activities[:2])}",
            f"Check the weather forecast for {destination} and pack accordingly"
        ]
    }}


# ---------------------------
# Build Graph
# ---------------------------
graph = StateGraph(TripState)
graph.add_node("planner", planner_agent)
graph.add_node("budget_agent", budget_agent)
graph.add_node("recommender", recommender_agent)

graph.add_edge("planner", "budget_agent")
graph.add_edge("budget_agent", "recommender")
graph.set_entry_point("planner")

trip_graph = graph.compile()


# ---------------------------
# API Models
# ---------------------------
class TripRequest(BaseModel):
    destination: str
    days: int
    budget: int
    interests: str

class TripResponse(BaseModel):
    id: Optional[int] = None
    plan: Optional[Dict[str, Any]] = None
    budget_check: Optional[Dict[str, Any]] = None
    recommendations: Optional[Dict[str, Any]] = None
    created_at: Optional[datetime] = None

class ContactRequest(BaseModel):
    name: str
    email: EmailStr
    message: str

class SavedTripResponse(BaseModel):
    id: int
    destination: str
    days: int
    budget: float
    interests: str
    plan: Dict[str, Any]
    budget_check: Dict[str, Any]
    recommendations: Dict[str, Any]
    created_at: datetime


# ---------------------------
# Image Generation
# ---------------------------
def fetch_image(query: str) -> str:
    """Fetch an image URL from Unsplash for a given query."""
    try:
        UNSPLASH_API_KEY = os.getenv("UNSPLASH_API_KEY")
        if not UNSPLASH_API_KEY:
            logging.error("❌ Missing UNSPLASH_API_KEY")
            return "https://via.placeholder.com/600x400?text=Missing+API+Key"

        url = "https://api.unsplash.com/search/photos"
        params = {"query": query, "per_page": 1, "orientation": "landscape"}
        headers = {"Authorization": f"Client-ID {UNSPLASH_API_KEY}"}
        logging.info(f"🔍 Fetching image for: {query}")
        res = requests.get(url, headers=headers, params=params).json()
        if res.get("results"):
            image_url = res["results"][0]["urls"]["regular"]
            logging.info(f"✅ Found image: {image_url}")
            return image_url
    except Exception as e:
        logging.error(f"❌ Error fetching image: {e}")
    return "https://via.placeholder.com/600x400?text=Image+Not+Found"

# ---------------------------
# Routes
# ---------------------------
@app.post("/plan-trip/", response_model=TripResponse)
async def plan_trip(request: TripRequest, db: Session = Depends(get_db)):
    try:
        # Initialize trip state
        inputs: TripState = {
            "destination": request.destination,
            "days": request.days,
            "budget": request.budget,
            "interests": request.interests
        }
        
        # Log input data
        logging.info("📥 Received request data:")
        logging.info(json.dumps(inputs, indent=2))
        
        # Get trip plan
        logging.info(f"🌍 Planning trip to {request.destination} for {request.days} days")
        result = trip_graph.invoke(inputs)
        
        # Log the generated plan
        logging.info("📤 Generated trip plan:")
        logging.info(json.dumps(result.get("plan", {}), indent=2))
        
        # Log budget check
        logging.info("💰 Budget validation:")
        logging.info(json.dumps(result.get("budget_check", {}), indent=2))
        
        # Log recommendations
        logging.info("💡 Travel recommendations:")
        logging.info(json.dumps(result.get("recommendations", {}), indent=2))
        
        if not result.get("plan"):
            raise HTTPException(status_code=500, detail="Failed to generate trip plan")
        
        # Log success
        num_activities = sum(len(day["activities"]) for day in result["plan"]["day_wise_plan"])
        logging.info(f"✅ Generated plan with {num_activities} activities across {request.days} days")
        
        # Save to database
        saved_trip = SavedTrip(
            destination=request.destination,
            days=request.days,
            budget=request.budget,
            interests=request.interests,
            plan=result["plan"],
            budget_check=result["budget_check"],
            recommendations=result["recommendations"]
        )
        db.add(saved_trip)
        db.commit()
        db.refresh(saved_trip)
        
        return TripResponse(
            id=saved_trip.id,
            plan=result["plan"],
            budget_check=result["budget_check"],
            recommendations=result["recommendations"],
            created_at=saved_trip.created_at
        )
    except Exception as e:
        logging.error(f"❌ Error in /plan-trip/: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/saved-trips/", response_model=List[SavedTripResponse])
async def get_saved_trips(db: Session = Depends(get_db)):
    """Get all saved trip plans."""
    trips = db.query(SavedTrip).order_by(SavedTrip.created_at.desc()).all()
    return trips

@app.get("/saved-trips/{trip_id}", response_model=SavedTripResponse)
async def get_saved_trip(trip_id: int, db: Session = Depends(get_db)):
    """Get a specific saved trip plan."""
    trip = db.query(SavedTrip).filter(SavedTrip.id == trip_id).first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return trip

@app.delete("/saved-trips/{trip_id}")
async def delete_saved_trip(trip_id: int, db: Session = Depends(get_db)):
    """Delete a saved trip plan."""
    trip = db.query(SavedTrip).filter(SavedTrip.id == trip_id).first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    db.delete(trip)
    db.commit()
    return {"status": "success", "message": f"Trip {trip_id} deleted successfully"}

@app.post("/contact/")
async def submit_contact(request: ContactRequest, db: Session = Depends(get_db)):
    """Submit a contact form message."""
    message = ContactMessage(
        name=request.name,
        email=request.email,
        message=request.message
    )
    db.add(message)
    db.commit()
    return {"status": "success", "message": "Thank you for your message!"}

@app.get("/generate-image/")
def get_activity_image(prompt: str):
    """Generate an image for an activity."""
    try:
        image_url = fetch_image(prompt)
        return {"image_url": image_url}
    except Exception as e:
        logging.error(f"❌ Error in /generate-image/: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/health")
async def health_check():
    return {"status": "healthy"}
