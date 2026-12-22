from setuptools import find_packages, setup

setup(
    name="researcher",
    version="1.0.2",
    packages=find_packages(),
    scripts=["bin/research_worker.py"],
    entry_points={"scrapy": ["settings = researcher.settings"]},
)
