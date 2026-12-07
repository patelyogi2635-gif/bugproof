import subprocess


def add_item(item, bucket=[]):
    bucket.append(item)
    return bucket


def total(values):
    return sum(values) + missing_offset


def check(value):
    assert (value, "value must be set")


def run(command):
    return subprocess.call(command, shell=True)


def load(text):
    import yaml

    return yaml.load(text)


def evaluate(expression):
    return eval(expression)
