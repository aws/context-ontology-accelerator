# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0 AND Unicode-3.0

"""Repair code points that a PDF's text layer gets wrong for CJK text.

Some PDF producers write a CJK ideograph's glyph under the look-alike code point
of a CJK radical in the font's ToUnicode CMap, and the space glyph under U+0001.
Chrome's PDF output (Skia) with Hiragino Sans does both: 用 comes out as ⽤
(U+2F64, Kangxi Radicals), 長 as ⻑ (U+2ED1, CJK Radicals Supplement), and every
space as U+0001. The correct text is in the PDF's ``/ActualText`` spans, which
PDFium follows and pdfminer (what ``unstructured`` reads with) does not.

The text looks right but is different text: a search or a keyword match for 業務用
does not find 業務⽤, and the embedding model and the LLM see other characters.

Only these code points change. NFKC on the whole text would also fold full-width
letters and digits, which changes identifiers such as model numbers.
"""

from __future__ import annotations

import logging
import operator
import unicodedata

logger = logging.getLogger(__name__)

# Kangxi Radicals (U+2F00..U+2FD5). NFKC maps all 214 to their unified
# ideographs, the same mapping as Unicode's EquivalentUnifiedIdeograph.txt.
_KANGXI_RADICALS = {cp: unicodedata.normalize("NFKC", chr(cp)) for cp in range(0x2F00, 0x2FD6)}

# CJK Radicals Supplement (U+2E80..U+2EF3). NFKC maps only U+2E9F and U+2EF3, so
# this table is the Equivalent_Unified_Ideograph property for the block, copied
# from EquivalentUnifiedIdeograph-18.0.0.txt (Unicode 18.0.0). U+2E80 has no
# equivalent; U+2E9A is unassigned.
#
# Two entries differ from that file. A producer writes a radical code point for
# an ideograph when the font draws both with one glyph, so what matters is the
# ideograph with the same shape. ⺫ (U+2EAB) is drawn 罒, not 目, and ⻏ (U+2ECF)
# is drawn 阝, not 邑. Chrome with Hiragino Sans writes 罒 as ⺫ and 阝 as ⻏.
#
# shortcut: the CJK Strokes block (U+31C0..) also has equivalents and is left out;
# no PDF producer has been seen writing strokes. Add it if one does.
#
# The Unicode data is distributed under this notice:
#
# UNICODE LICENSE V3
#
# COPYRIGHT AND PERMISSION NOTICE
#
# Copyright © 1991-2026 Unicode, Inc.
#
# NOTICE TO USER: Carefully read the following legal agreement. BY
# DOWNLOADING, INSTALLING, COPYING OR OTHERWISE USING DATA FILES, AND/OR
# SOFTWARE, YOU UNEQUIVOCALLY ACCEPT, AND AGREE TO BE BOUND BY, ALL OF THE
# TERMS AND CONDITIONS OF THIS AGREEMENT. IF YOU DO NOT AGREE, DO NOT
# DOWNLOAD, INSTALL, COPY, DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.
#
# Permission is hereby granted, free of charge, to any person obtaining a
# copy of data files and any associated documentation (the "Data Files") or
# software and any associated documentation (the "Software") to deal in the
# Data Files or Software without restriction, including without limitation
# the rights to use, copy, modify, merge, publish, distribute, and/or sell
# copies of the Data Files or Software, and to permit persons to whom the
# Data Files or Software are furnished to do so, provided that either (a)
# this copyright and permission notice appear with all copies of the Data
# Files or Software, or (b) this copyright and permission notice appear in
# associated Documentation.
#
# THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY
# KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT OF
# THIRD PARTY RIGHTS.
#
# IN NO EVENT SHALL THE COPYRIGHT HOLDER OR HOLDERS INCLUDED IN THIS NOTICE
# BE LIABLE FOR ANY CLAIM, OR ANY SPECIAL INDIRECT OR CONSEQUENTIAL DAMAGES,
# OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS,
# WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION,
# ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THE DATA
# FILES OR SOFTWARE.
#
# Except as contained in this notice, the name of a copyright holder shall
# not be used in advertising or otherwise to promote the sale, use or other
# dealings in these Data Files or Software without prior written
# authorization of the copyright holder.
_SUPPLEMENT_RADICALS = {
    0x2E81: 0x5382,  # ⺁ 厂
    0x2E82: 0x4E5B,  # ⺂ 乛
    0x2E83: 0x4E5A,  # ⺃ 乚
    0x2E84: 0x4E59,  # ⺄ 乙
    0x2E85: 0x4EBB,  # ⺅ 亻
    0x2E86: 0x5182,  # ⺆ 冂
    0x2E87: 0x20628,  # ⺇ 𠘨
    0x2E88: 0x5200,  # ⺈ 刀
    0x2E89: 0x5202,  # ⺉ 刂
    0x2E8A: 0x535C,  # ⺊ 卜
    0x2E8B: 0x353E,  # ⺋ 㔾
    0x2E8C: 0x5C0F,  # ⺌ 小
    0x2E8D: 0x5C0F,  # ⺍ 小
    0x2E8E: 0x5140,  # ⺎ 兀
    0x2E8F: 0x5C23,  # ⺏ 尣
    0x2E90: 0x5C22,  # ⺐ 尢
    0x2E91: 0x21BC2,  # ⺑ 𡯂
    0x2E92: 0x5DF3,  # ⺒ 巳
    0x2E93: 0x5E7A,  # ⺓ 幺
    0x2E94: 0x5F51,  # ⺔ 彑
    0x2E95: 0x2B739,  # ⺕ 𫜹
    0x2E96: 0x5FC4,  # ⺖ 忄
    0x2E97: 0x5FC3,  # ⺗ 心
    0x2E98: 0x624C,  # ⺘ 扌
    0x2E99: 0x6535,  # ⺙ 攵
    0x2E9B: 0x65E1,  # ⺛ 旡
    0x2E9C: 0x65E5,  # ⺜ 日
    0x2E9D: 0x6708,  # ⺝ 月
    0x2E9E: 0x6B7A,  # ⺞ 歺
    0x2E9F: 0x6BCD,  # ⺟ 母
    0x2EA0: 0x6C11,  # ⺠ 民
    0x2EA1: 0x6C35,  # ⺡ 氵
    0x2EA2: 0x6C3A,  # ⺢ 氺
    0x2EA3: 0x706C,  # ⺣ 灬
    0x2EA4: 0x722B,  # ⺤ 爫
    0x2EA5: 0x722B,  # ⺥ 爫
    0x2EA6: 0x4E2C,  # ⺦ 丬
    0x2EA7: 0x725B,  # ⺧ 牛
    0x2EA8: 0x72AD,  # ⺨ 犭
    0x2EA9: 0x738B,  # ⺩ 王
    0x2EAA: 0x24D14,  # ⺪ 𤴔
    0x2EAB: 0x7F52,  # ⺫ 罒 (Unicode: 目 U+76EE; see the note above the table)
    0x2EAC: 0x793A,  # ⺬ 示
    0x2EAD: 0x793B,  # ⺭ 礻
    0x2EAE: 0x25AD7,  # ⺮ 𥫗
    0x2EAF: 0x7CF9,  # ⺯ 糹
    0x2EB0: 0x7E9F,  # ⺰ 纟
    0x2EB1: 0x7F53,  # ⺱ 罓
    0x2EB2: 0x7F52,  # ⺲ 罒
    0x2EB3: 0x34C1,  # ⺳ 㓁
    0x2EB4: 0x5197,  # ⺴ 冗
    0x2EB5: 0x2626B,  # ⺵ 𦉫
    0x2EB6: 0x7F8A,  # ⺶ 羊
    0x2EB7: 0x2634C,  # ⺷ 𦍌
    0x2EB8: 0x2634B,  # ⺸ 𦍋
    0x2EB9: 0x8002,  # ⺹ 耂
    0x2EBA: 0x8080,  # ⺺ 肀
    0x2EBB: 0x807F,  # ⺻ 聿
    0x2EBC: 0x8089,  # ⺼ 肉
    0x2EBD: 0x26951,  # ⺽ 𦥑
    0x2EBE: 0x8279,  # ⺾ 艹
    0x2EBF: 0x8279,  # ⺿ 艹
    0x2EC0: 0x8279,  # ⻀ 艹
    0x2EC1: 0x864E,  # ⻁ 虎
    0x2EC2: 0x8864,  # ⻂ 衤
    0x2EC3: 0x8980,  # ⻃ 覀
    0x2EC4: 0x897F,  # ⻄ 西
    0x2EC5: 0x89C1,  # ⻅ 见
    0x2EC6: 0x89D2,  # ⻆ 角
    0x2EC7: 0x278B2,  # ⻇ 𧢲
    0x2EC8: 0x8BA0,  # ⻈ 讠
    0x2EC9: 0x8D1D,  # ⻉ 贝
    0x2ECA: 0x27FB7,  # ⻊ 𧾷
    0x2ECB: 0x8F66,  # ⻋ 车
    0x2ECC: 0x8FB6,  # ⻌ 辶
    0x2ECD: 0x8FB6,  # ⻍ 辶
    0x2ECE: 0x8FB6,  # ⻎ 辶
    0x2ECF: 0x961D,  # ⻏ 阝 (Unicode: 邑 U+9091; see the note above the table)
    0x2ED0: 0x9485,  # ⻐ 钅
    0x2ED1: 0x9577,  # ⻑ 長
    0x2ED2: 0x9578,  # ⻒ 镸
    0x2ED3: 0x957F,  # ⻓ 长
    0x2ED4: 0x95E8,  # ⻔ 门
    0x2ED5: 0x28E0F,  # ⻕ 𨸏
    0x2ED6: 0x961D,  # ⻖ 阝
    0x2ED7: 0x96E8,  # ⻗ 雨
    0x2ED8: 0x9752,  # ⻘ 青
    0x2ED9: 0x97E6,  # ⻙ 韦
    0x2EDA: 0x9875,  # ⻚ 页
    0x2EDB: 0x98CE,  # ⻛ 风
    0x2EDC: 0x98DE,  # ⻜ 飞
    0x2EDD: 0x98DF,  # ⻝ 食
    0x2EDE: 0x2967F,  # ⻞ 𩙿
    0x2EDF: 0x98E0,  # ⻟ 飠
    0x2EE0: 0x9963,  # ⻠ 饣
    0x2EE1: 0x29810,  # ⻡ 𩠐
    0x2EE2: 0x9A6C,  # ⻢ 马
    0x2EE3: 0x9AA8,  # ⻣ 骨
    0x2EE4: 0x9B3C,  # ⻤ 鬼
    0x2EE5: 0x9C7C,  # ⻥ 鱼
    0x2EE6: 0x9E1F,  # ⻦ 鸟
    0x2EE7: 0x5364,  # ⻧ 卤
    0x2EE8: 0x9EA6,  # ⻨ 麦
    0x2EE9: 0x9EC4,  # ⻩ 黄
    0x2EEA: 0x9EFE,  # ⻪ 黾
    0x2EEB: 0x6589,  # ⻫ 斉
    0x2EEC: 0x9F50,  # ⻬ 齐
    0x2EED: 0x6B6F,  # ⻭ 歯
    0x2EEE: 0x9F7F,  # ⻮ 齿
    0x2EEF: 0x7ADC,  # ⻯ 竜
    0x2EF0: 0x9F99,  # ⻰ 龙
    0x2EF1: 0x9F9C,  # ⻱ 龜
    0x2EF2: 0x4E80,  # ⻲ 亀
    0x2EF3: 0x9F9F,  # ⻳ 龟
}

_TRANSLATION: dict[int, int | str] = {**_SUPPLEMENT_RADICALS, **_KANGXI_RADICALS, 0x0001: " "}


def normalize_pdf_text_layer(text: str, *, filename: str = "") -> str:
    """Map CJK radicals to their unified ideographs and U+0001 to a space.

    A radical the document means as a radical (a list of the 214 Kangxi radicals,
    say) is replaced too: the text layer does not say which one it is. Each repair
    is counted in an INFO log so it can be seen.

    Args:
        text: Text read from a PDF's own text layer.
        filename: For the log.

    Returns:
        The text with only those code points replaced, each by one character.
        Applying it twice gives the same result as applying it once.
    """
    repaired = text.translate(_TRANSLATION)
    if repaired != text:
        logger.info(
            "Repaired CJK radicals and U+0001 in a PDF text layer",
            extra={"doc_filename": filename, "repaired_code_points": sum(map(operator.ne, text, repaired))},
        )
    return repaired
