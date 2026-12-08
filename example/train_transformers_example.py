#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Log a Hugging Face Trainer run to Visdom.

Requires: pip install torch transformers accelerate

Trains a tiny model on synthetic data, so nothing is downloaded.
"""

import torch
from transformers import Trainer, TrainingArguments

import visdom
from visdom.loggers import VisdomCallback


class Classifier(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.linear = torch.nn.Linear(20, 2)

    def forward(self, x, labels):
        logits = self.linear(x)
        loss = torch.nn.functional.cross_entropy(logits, labels)
        return {"loss": loss, "logits": logits}


def make_data(n):
    x = torch.randn(n, 20)
    labels = (x.sum(dim=1) > 0).long()
    return [{"x": xi, "labels": yi} for xi, yi in zip(x, labels)]


def compute_metrics(eval_pred):
    logits, labels = eval_pred
    return {"accuracy": float((logits.argmax(axis=-1) == labels).mean())}


def main():
    torch.manual_seed(42)
    viz = visdom.Visdom()
    args = TrainingArguments(
        output_dir="transformers_example_output",
        num_train_epochs=5,
        per_device_train_batch_size=16,
        learning_rate=1e-2,
        logging_steps=5,
        eval_strategy="steps",
        eval_steps=20,
        save_strategy="no",
        report_to="none",
    )
    trainer = Trainer(
        model=Classifier(),
        args=args,
        train_dataset=make_data(800),
        eval_dataset=make_data(200),
        compute_metrics=compute_metrics,
        callbacks=[VisdomCallback(viz, params={"dataset": "synthetic"})],
    )
    trainer.train()


if __name__ == "__main__":
    main()
