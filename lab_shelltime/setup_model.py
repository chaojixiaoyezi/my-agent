"""lead 12-19: give the admin (local/main) a fake loopback model profile, select it, and share it as the initial model
of all other users, through the product's own profile helpers. argv: <MY_AGENT_HOME root> <api_base>"""
import sys, uuid
from types import SimpleNamespace
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.settings.model_profiles import _save_profiles, model_profiles_path, read_model_profiles
from agent_py_agent.agent.settings.model_provider_operations import mutate_profiles
from agent_py_agent.agent.settings.shared_model_catalog import set_initial_profile
from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner

hp = home_paths_with_owner(home_paths(sys.argv[1]), ensure_owner_home(sys.argv[1]))
path = model_profiles_path(hp)
path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
pid = str(uuid.uuid4())
with locked_json_path(path, blocking=True):
    data = read_model_profiles(path)
    mutate_profiles(data, "add", {"profile_id": pid, "profile": {
        "model_name": "fake-shell", "model_backend": "openai_compatible", "api_base": sys.argv[2],
        "api_key": "lab-synthetic-placeholder", "model_context_window_tokens": 100000, "capability": "agentic"}})
    mutate_profiles(data, "select", {"profile_id": pid})
    _save_profiles(path, data)
set_initial_profile(SimpleNamespace(home_paths=hp), pid)
print("profile", pid[:8], "selected+initial", path.name[:12])
