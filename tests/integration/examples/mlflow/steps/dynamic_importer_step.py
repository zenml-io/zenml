"""Loads new data for the inference pipeline."""

#  Copyright (c) ZenML GmbH 2022. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at:
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express
#  or implied. See the License for the specific language governing
#  permissions and limitations under the License.
import numpy as np  # type: ignore [import]
from sklearn import datasets
from typing_extensions import Annotated

from zenml import step


@step(enable_cache=False)
def dynamic_importer() -> Annotated[np.ndarray, "data"]:
    """Loads 8x8 digit images to serve as new inference data.

    The images come from scikit-learn's bundled digits dataset, so the test
    needs no network access. Their 0-16 pixel values are scaled to 0-255 to
    match the raw image range that `predict_preprocessor` expects.

    Returns:
        Annotated[np.ndarray, "data"]: 8x8 image data as a numpy array.
    """
    images = datasets.load_digits().images[-100:]
    return images * (255.0 / 16.0)
