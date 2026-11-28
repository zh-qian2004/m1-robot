"""Resolve the optional noise profile without modifying its data or schema."""
from pathlib import Path


def load_configured_profile(config, root):
    value = config.get("algorithm", {}).get("noise_profile_path")
    if value in (None, ""):
        return None, None
    if not isinstance(value, str):
        raise ValueError("algorithm.noise_profile_path must be a path string")
    root = Path(root).resolve()
    path = Path(value)
    path = path.resolve() if path.is_absolute() else (root / path).resolve()
    try:
        path.relative_to(root / "data")
    except ValueError as error:
        raise ValueError("noise profile must be stored inside this service's data directory") from error
    from localization.noise_profile import load_profile
    profile = load_profile(path)
    metadata = profile.get("metadata", {})
    identifier = profile.get("profile_id", metadata.get("profile_id"))
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("noise profile has no valid profile_id")
    return profile, identifier
