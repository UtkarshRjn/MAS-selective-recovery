from agentrec import policies
from agentrec.fault_schedule import FaultSpec
from agentrec.mechanism.harness import run_cell
from agentrec.mechanism.spec import CaseSpec, Reference, Schedule, Trigger, StepSpec
from agentrec.verifiers import passed, failed
import pytest

@pytest.mark.parametrize('policy,repairs,attempts,success', [
    ('online', [0], 2, True),
    ('online_no_fallback', [0,1], 1, True),
    ('online_no_fallback', [0,0], 1, False),
])
def test_rejection(policy,repairs,attempts,success):
    visits, requests=[],[]
    def produce(values,ctx):
        visits.append(1)
        return {'x':1}
    def repair(claim,world,values):
        requests.append(claim)
        return repairs[len(requests)-1]
    sch=Schedule('bad',('bad',),{'bad':Trigger('delay')})
    case=CaseSpec('check','test','one producer and one consumer',(
        StepSpec('producer','p',('x',),produce),
        StepSpec('consumer','c',('y',),lambda v,c:{'y':v['x']},reads=('x',))),
        ('y',),{}, {},(FaultSpec('bad','producer','x',lambda _:0),),(sch,),
        lambda w:{'x':lambda e,c:passed(e) if e.value==1 else failed(e,'incorrect')},
        list,lambda w:{},corrector=repair,answer_oracle=lambda v,w:v['y']==1,
        reference_factory=lambda s,i:Reference({}, {}, [],{}, {},{},[]))
    row=run_cell(case,sch,0,policies.get(policy),correction_budget=2).row
    assert len(visits)==attempts and len(requests)==len(repairs)
    assert (row['outcome']=='safe_completion')==success
