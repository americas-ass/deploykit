from setuptools import setup

setup(
    name="deploykit",
    version="1.0.0",
    description="One-Command Deployment",
    py_modules=["deploykit"],
    python_requires=">=3.10",
    entry_points={
        "console_scripts": [
            "deploykit=deploykit:main",
        ],
    },
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: Other/Proprietary License",
        "Operating System :: OS Independent",
    ],
)
