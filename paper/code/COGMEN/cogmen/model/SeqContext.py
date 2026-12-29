import torch
import torch.nn as nn
from torch.nn.utils.rnn import pack_padded_sequence, pad_packed_sequence
import math
from enum import Enum

class Modality(Enum):
    AUDIO='a'
    TEXT='t'
    VIDEO='v'

SHARED_EMBEDDING_SIZE   = 256
MAX_UTTERANCE_COUNT = 110
MODALITY_COUNT          = 3

class SeqContext(nn.Module):
    def __init__(self, u_dim, g_dim, args):
        super(SeqContext, self).__init__()
        self.input_size = u_dim
        self.hidden_dim = g_dim
        self.device = args.device
        self.dropout = nn.Dropout(args.drop_rate)
        self.args = args
        dataset_embedding_dims = args.dataset_embedding_dims[args.dataset]

        self.input_size = dataset_embedding_dims[args.modalities]
        self.nhead = 1
        for h in range(7, 15):
            if self.input_size % h == 0:
                self.nhead = h
                break

        # both unused; creating the embedding consumes random numbers, so the same seed gives
        # the same initial weights as the official COGMEN code
        self.encoding_layer = nn.Embedding(110, self.input_size)
        self.LayerNorm = nn.LayerNorm(self.input_size)

        if args.log_in_comet and not args.tuning:
            args.experiment.log_parameter(
                "input_feature_dims", self.input_size, step=None
            )
            args.experiment.log_parameter("nheads_in_SeqContext", self.nhead, step=None)

        self.use_transformer = False
        self.use_modality_tokens = False
        self.fusion = None
        if args.rnn == "lstm":
            print("SeqContext-> USING LSTM")
            self.rnn = nn.LSTM(
                self.input_size,
                self.hidden_dim // 2,
                dropout=args.drop_rate,
                bidirectional=True,
                num_layers=args.seqcontext_nlayer,
                batch_first=True,
            )
        elif args.rnn == "gru":
            print("SeqContext-> USING GRU")
            self.rnn = nn.GRU(
                self.input_size,
                self.hidden_dim // 2,
                dropout=args.drop_rate,
                bidirectional=True,
                num_layers=args.seqcontext_nlayer,
                batch_first=True,
            )
        elif args.rnn == "transformer":
            print("SeqContext-> USING Transformer")
            self.use_transformer = True
            encoder_layer = torch.nn.TransformerEncoderLayer(
                d_model=self.input_size,
                nhead=self.nhead,
                dropout=args.drop_rate,
                batch_first=True,
            )
            self.transformer_encoder = torch.nn.TransformerEncoder(
                encoder_layer, num_layers=args.seqcontext_nlayer
            )
            self.transformer_out = torch.nn.Linear(
                self.input_size, self.hidden_dim, bias=True
            )
            print("args.drop_rate:", args.drop_rate)
        elif args.rnn == "modality_split_transformer":
            print("SeqContext-> USING Transformer with modality splitting")
            self.use_modality_tokens = True
            self.hide_video = args.hide_video

            self.audio_size = dataset_embedding_dims[Modality.AUDIO.value]
            self.text_size  = dataset_embedding_dims[Modality.TEXT.value]
            self.video_size = dataset_embedding_dims[Modality.VIDEO.value]

            self.audio_encoding_layer = nn.Linear(self.audio_size, SHARED_EMBEDDING_SIZE)
            self.text_encoding_layer  = nn.Linear(self.text_size,  SHARED_EMBEDDING_SIZE)
            self.video_encoding_layer = nn.Linear(self.video_size, SHARED_EMBEDDING_SIZE)

            self.modality_embedding      = nn.Embedding(MODALITY_COUNT,          SHARED_EMBEDDING_SIZE)
            self.utterance_embedding = nn.Embedding(MAX_UTTERANCE_COUNT, SHARED_EMBEDDING_SIZE )

            self.LayerNorm_a = nn.LayerNorm(SHARED_EMBEDDING_SIZE)
            self.LayerNorm_t = nn.LayerNorm(SHARED_EMBEDDING_SIZE)
            self.LayerNorm_v = nn.LayerNorm(SHARED_EMBEDDING_SIZE)
            if args.no_modality_norm:
                self.LayerNorm_a = self.LayerNorm_t = self.LayerNorm_v = nn.Identity()
                nn.init.normal_(self.modality_embedding.weight, std=0.02)
                nn.init.normal_(self.utterance_embedding.weight, std=0.02)

            self.input_size = SHARED_EMBEDDING_SIZE
            encoder_layer = torch.nn.TransformerEncoderLayer(
                d_model=self.input_size,
                nhead=8, # 256 divisible by 8
                dropout=args.drop_rate,
                batch_first=True,
                norm_first=args.pre_norm,
            )
            self.transformer_encoder = torch.nn.TransformerEncoder(
                encoder_layer, num_layers=args.seqcontext_nlayer, enable_nested_tensor=False
            )
            self.transformer_out = torch.nn.Linear(
                self.input_size, self.hidden_dim, bias=True
            )
            if args.concat_fusion:
                # concatenated modality tokens -> one vector per utterance; starts as the plain mean
                self.fusion = nn.Linear(MODALITY_COUNT * self.hidden_dim, self.hidden_dim)
                with torch.no_grad():
                    self.fusion.weight.copy_(torch.eye(self.hidden_dim).repeat(1, MODALITY_COUNT) / MODALITY_COUNT)
                    self.fusion.bias.zero_()
            print("args.drop_rate:", args.drop_rate)

    def encode_tokens(self, lengths, x, hidden = None):
        B, L, _ = x.shape # B - number of conversations, L number of max utterances in any conversation
        a, t, v = torch.split(x, [self.audio_size, self.text_size, self.video_size], dim=-1)

        a = self.LayerNorm_a(self.audio_encoding_layer(a))
        t = self.LayerNorm_t(self.text_encoding_layer(t))
        v = self.LayerNorm_v(self.video_encoding_layer(v))
        tokens = torch.stack([a,t,v], dim = 2)
        mod_ids = torch.arange(MODALITY_COUNT, device=x.device)
        utt_ids = torch.arange(L, device=x.device)
        mod_emb = self.modality_embedding(mod_ids)
        utt_emb = self.utterance_embedding(utt_ids)

        tokens = tokens + mod_emb[None, None, :, :] + utt_emb[None, :, None, :]
        # tokens are of shape [B, L, 3, 256] = B conversations with L utterances at most, each having 3 modalities with 256-D embeddings
        # mod_emb are generated as [1, 1, 3, 256] - positional vector that indicates which modality the token represents
        # utt_emb are generated as [1, L, 1, 256] - positional vector that indicates which utterance the token belongs to
        tokens = tokens.reshape(B, L * MODALITY_COUNT, SHARED_EMBEDDING_SIZE) # tokens are now a_1 t_1 v_1 a_2 t_2 v_2 ...
        
        positions = torch.arange(L, device = x.device)[None, :]
        ignored_positions = positions >= lengths[:, None]
        ignored_positions = ignored_positions.repeat_interleave(MODALITY_COUNT, dim=1) # [B, 3L], True = padding
        if hidden is not None:
            if hidden.shape != (B, L, MODALITY_COUNT):
                raise ValueError(f"hidden must be {(B, L, MODALITY_COUNT)}, got {tuple(hidden.shape)}")
            hidden_mask = hidden.reshape(B, L * MODALITY_COUNT)
            ignored_positions |= hidden_mask

        tokens = self.transformer_encoder(tokens, src_key_padding_mask=ignored_positions) # [B, 3L, 256]
        tokens = self.transformer_out(tokens)                               # [B, 3L, hidden_dim]
        return tokens.reshape(B, L, MODALITY_COUNT, self.hidden_dim)        # [B, L, 3, hidden_dim]

    def aggregate_tokens(self, tokens, hidden = None):
        if self.fusion is not None:
            if hidden is not None:
                # hidden tokens become zeros, the visible ones are scaled up to make up for them
                visible = (~hidden).unsqueeze(-1).float()
                tokens = tokens * visible * MODALITY_COUNT / visible.sum(dim=2, keepdim=True).clamp(min=1)
            return self.fusion(tokens.flatten(start_dim=2)) # [B, L, 3 * hidden_dim] -> [B, L, hidden_dim]
        if hidden is None:
            return tokens.mean(dim=2)
        visible = (~hidden).unsqueeze(-1).float()
        visible_tokens = tokens * visible
        return visible_tokens.sum(dim=2) / visible.sum(dim=2).clamp(min=1)

    def forward(self, text_len_tensor, text_tensor):
        if self.use_transformer:
            rnn_out = self.transformer_encoder(text_tensor)
            rnn_out = self.transformer_out(rnn_out)
        elif self.use_modality_tokens:
            hidden = None
            if self.hide_video:
                # video is hidden in training and evaluation, so the model never sees it
                B, L, _ = text_tensor.shape
                hidden = torch.zeros(B, L, MODALITY_COUNT, dtype=torch.bool, device=text_tensor.device)
                hidden[:, :, 2] = True
            return self.aggregate_tokens(self.encode_tokens(text_len_tensor, text_tensor, hidden), hidden)
        else:
            packed = pack_padded_sequence(
                text_tensor, text_len_tensor, batch_first=True, enforce_sorted=False
            )
            rnn_out, (_, _) = self.rnn(packed, None)
            rnn_out, _ = pad_packed_sequence(rnn_out, batch_first=True)

        return rnn_out

    def swish(self, x):
        """https://arxiv.org/abs/1710.05941"""
        return x * torch.sigmoid(x)
