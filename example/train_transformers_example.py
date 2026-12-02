#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import tempfile
import torch
from torch import nn
from torch.utils.data import Dataset
from transformers import Trainer, TrainingArguments

import visdom
from visdom.loggers import VisdomCallback


class SyntheticDataset(Dataset):
    def __init__(self, x, y):
        self.x = x
        self.y = y

    def __len__(self):
        return len(self.x)

    def __getitem__(self, idx):
        return {"x": self.x[idx], "labels": self.y[idx]}


class TinyClassifier(nn.Module):
    def __init__(self, in_features=20):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(in_features, 32),
            nn.ReLU(),
            nn.Linear(32, 2),
        )
        self.loss_fn = nn.CrossEntropyLoss()

    def forward(self, x, labels=None):
        logits = self.net(x)
        loss = self.loss_fn(logits, labels) if labels is not None else None
        return {"loss": loss, "logits": logits}


def compute_metrics(eval_pred):
    logits, labels = eval_pred
    preds = logits.argmax(axis=-1)
    return {"accuracy": float((preds == labels).mean())}


def main():
    torch.manual_seed(42)
    x = torch.randn(400, 20)
    y = (x[:, :10].sum(dim=1) > 0).long()
    train_ds = SyntheticDataset(x[:320], y[:320])
    eval_ds = SyntheticDataset(x[320:], y[320:])

    viz = visdom.Visdom()
    callback = VisdomCallback(viz, env="transformers_run")

    with tempfile.TemporaryDirectory() as tmpdir:
        args = TrainingArguments(
            output_dir=tmpdir,
            max_steps=40,
            per_device_train_batch_size=32,
            per_device_eval_batch_size=32,
            learning_rate=1e-2,
            logging_steps=5,
            eval_strategy="steps",
            eval_steps=10,
            save_strategy="no",
            report_to="none",
        )
        trainer = Trainer(
            model=TinyClassifier(),
            args=args,
            train_dataset=train_ds,
            eval_dataset=eval_ds,
            compute_metrics=compute_metrics,
            callbacks=[callback],
        )
        trainer.train()


if __name__ == "__main__":
    main()
