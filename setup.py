from setuptools import find_packages, setup

setup(
    name="researcher",
    version="1.1.1",
    packages=find_packages(),
    scripts=["bin/research_worker.py", "bin/research_fetch.py"],
    entry_points={"scrapy": ["settings = researcher.settings"]},
)
