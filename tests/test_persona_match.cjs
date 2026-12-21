const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const html = execFileSync(process.env.PYTHON || 'python3',['-c',`
import ast,json
fn=next(n for n in ast.parse(open('bot.py').read()).body if getattr(n,'name','')=='create_date_page')
fn.decorator_list=[]
scope={'load_active_persona_names':lambda:['Demo'],'json':json}
exec(compile(ast.Module(body=[fn],type_ignores=[]),'test','exec'),scope)
print(scope['create_date_page']()[0])
`],{encoding:'utf8'});
const script = html.split('<script>').pop().split('</script>')[0];
new Function(script);
const pick = new Function(script.slice(script.indexOf('function closestPersona'),script.indexOf('async function prefillMate'))+'; return closestPersona')();
assert.equal(pick('Dana Queen',['Dana','DANA QUEEN','Dana Queen']),'Dana Queen');
assert.equal(pick('Дана',['Diana','Dana Queen']),'Dana Queen');
assert.equal(pick('  Súnny 🌞',['Sandy','Sunny']),'Sunny');
assert.equal(pick('Kamila',['Karen','Camila']),'Camila');
assert.equal(pick('נועה',['נועה 2','דנה']),'נועה 2');
assert.equal(pick('Demo',[]),'');
assert.equal(pick('', ['Demo']),'');
assert.equal(pick('Dana Queen',['Queen','Dana']),'Dana');
