"""Compatibility import of the shared, pure-domain motorbike taxonomy."""

from sniffer.domain.motorbike_models import (
    BODY_ELECTRIC,
    BODY_MANUAL,
    BODY_SCOOTER,
    BODY_UNDERBONE,
    MODEL_SLUGS,
    MODELS_BY_CATEGORY,
    MOTORBIKE_BRANDS,
    MOTORBIKE_MODELS,
    TRANSMISSION_BY_BODY,
    MotorbikeModel,
)

__all__ = [
    "BODY_ELECTRIC",
    "BODY_MANUAL",
    "BODY_SCOOTER",
    "BODY_UNDERBONE",
    "MODELS_BY_CATEGORY",
    "MODEL_SLUGS",
    "MOTORBIKE_BRANDS",
    "MOTORBIKE_MODELS",
    "TRANSMISSION_BY_BODY",
    "MotorbikeModel",
]
