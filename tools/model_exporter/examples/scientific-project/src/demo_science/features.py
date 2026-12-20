from demo_feature_helper import multiply


def weighted_sum(values, weights):
    return sum(multiply(a,b) for a,b in zip(values, weights, strict=True))
