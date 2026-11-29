import os
from collections import deque

from qgis.core import QgsProcessingLayerPostProcessorInterface

from ..core.logging_utils import log_warning

STYLES_DIR = os.path.dirname(__file__)

# QGIS only keeps a *non-owning* pointer to a layer post-processor, and the Processing algorithm
# instance that created it is garbage-collected as soon as the run ends - i.e. possibly before the
# layer finishes loading on the canvas. A bounded module-level deque keeps the Python objects alive.
_KEEP_ALIVE: deque = deque(maxlen=64)


class QmlStylePostProcessor(QgsProcessingLayerPostProcessorInterface):
    """Applies a bundled .qml symbology template to a Processing output layer upon canvas load."""

    def __init__(self, qml_path: str):
        super().__init__()
        self.qml_path = qml_path

    def postProcessLayer(self, layer, context, feedback):
        if layer is None or not layer.isValid():
            return
        if not os.path.exists(self.qml_path):
            feedback.pushWarning(f"QML style file not found: {self.qml_path}")
            return
        msg, ok = layer.loadNamedStyle(self.qml_path)
        if ok:
            layer.triggerRepaint()
        else:
            log_warning(f"Failed to apply QML style ({self.qml_path}): {msg}")
            feedback.pushWarning(f"Failed to apply QML style ({self.qml_path}): {msg}")


def attach_qml_style(context, layer_id: str, qml_filename: str, registry_list=None) -> None:
    """Register a QmlStylePostProcessor for ``layer_id`` (``registry_list`` is accepted but unused)."""
    if context is None or not layer_id or not context.willLoadLayerOnCompletion(layer_id):
        return
    processor = QmlStylePostProcessor(os.path.join(STYLES_DIR, qml_filename))
    _KEEP_ALIVE.append(processor)
    context.layerToLoadOnCompletionDetails(layer_id).setPostProcessor(processor)
