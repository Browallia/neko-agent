from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, StrictBool

from backend.knowledge import skills

router = APIRouter()


class SkillInput(BaseModel):
    title: str
    trigger: str
    executor: str = "main"
    content: str


class PluginSkillToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class PluginSkillClone(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_slug: str | None = None


@router.get("/api/skills")
def skill_index():
    return skills.list_skills()


@router.get("/api/skills/{slug}")
def skill_detail(slug: str):
    return skills.read_skill(slug)


@router.put("/api/skills/{slug}")
def put_skill(slug: str, body: SkillInput):
    return skills.save_skill(slug, **body.model_dump())


@router.patch("/api/skills/{slug}/toggle")
def toggle_plugin_skill(slug: str, body: PluginSkillToggle):
    return skills.set_plugin_skill_enabled(slug, body.enabled)


@router.post("/api/skills/{slug}/clone")
def clone_plugin_skill(slug: str, body: PluginSkillClone | None = None):
    return skills.clone_plugin_skill(slug, body.target_slug if body else None)


@router.delete("/api/skills/{slug}", status_code=204)
def remove_skill(slug: str):
    skills.delete_skill(slug)
