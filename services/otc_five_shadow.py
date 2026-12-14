"""Fresh prospective comparison; never re-label the old 3/4 cohort."""
from services.otc_dmi_shadow import VARIANTS
from services.otc_dmi_shadow import candidates as dmi_candidates
from services.otc_quality_shadow import QualityShadow
from services.otc_quality_shadow import report as paired_report

VERSION="dmi-paired-4v5-v1"

class FiveShadow(QualityShadow):
    filename="quality-4v5-shadow.db"
    label="S1-S5 paired 4v5"

    def candidate_rows(self,snapshot,now):
        rows=[]
        for row in dmi_candidates(snapshot,now):
            if snapshot[3] and row["entry_at"]+360>snapshot[3]:
                continue
            row.update(expires_at=row["entry_at"]+300,
                       version=VERSION+":"+row["experiment"]["strategy"])
            row["experiment"]=dict(row["experiment"],version=VERSION,attempts=5)
            rows.append(row)
        return rows

def report(root,strategy="all",now=None,*,segment="all"):
    return paired_report(root,strategy,now,segment=segment,version=VERSION,
        variants=VARIANTS,filename=FiveShadow.filename,limits=(4,5),
        title="🧪 Новый фон · 4 / 5 попыток")
