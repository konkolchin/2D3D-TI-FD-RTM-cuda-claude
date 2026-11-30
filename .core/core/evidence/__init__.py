"""Evidence v2: the only way an artifact is built, validated and written.

  validate  -- InvalidArtifactError, validate_artifact(); CLI checks one file
  write     -- build_artifact(), write_evidence() (validate first, then atomic)
  index     -- evidence/INDEX.md derived from the artifacts themselves
"""
