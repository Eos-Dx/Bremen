import json

from .features import weighted_sum


def predict(values, artifact):
    model=json.loads(artifact.read_text())
    return weighted_sum(values,model["weights"])+model["bias"]

def smoke(artifact, config_dir, golden_dir, aux_interpreters):
    case=json.loads((golden_dir/"case.json").read_text())
    return predict(case["input"],artifact)==case["expected"]
