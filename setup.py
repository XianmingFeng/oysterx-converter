from setuptools import setup


setup(
    name="oysterx-converter",
    version="0.1.0",
    description="Convert OysterX map-record backups to GPX/XML, including Fog of World friendly exports.",
    long_description=open("README.md", encoding="utf-8").read(),
    long_description_content_type="text/markdown",
    py_modules=["convert_oysterx"],
    python_requires=">=3.9",
    license="GPL-3.0-or-later",
    entry_points={
        "console_scripts": [
            "oysterx-convert=convert_oysterx:main",
        ],
    },
)
