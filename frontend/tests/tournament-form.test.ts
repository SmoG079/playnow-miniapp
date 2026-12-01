import { describe,it,expect } from "vitest";
import { drawCutoffChoices, tournamentFieldIssues } from "../src/domain/tournament-form";
import { defaultConfig } from "../src/services/tournaments";
const valid=()=>({title:"个人比赛",auto_title:false,start_date:"2026-11-01",start:"09:00",end_date:"2026-11-01",end:"17:00",city:"南京市",address:"地图地点",latitude:0,longitude:0,max_participants:16,entry_fee:"0",courts:"1号场地",registration_hours:"0",cancellation_hours:"1"});
describe("actionable tournament form validation",()=>{
 it("accepts a complete personal tournament without requiring a club",()=>{
  expect(tournamentFieldIssues(valid(),defaultConfig(),null)).toEqual([]);
 });
 it("collects all missing fields including collapsed settings without treating empty numbers as zero",()=>{
  const form={...valid(),title:"",address:"",latitude:null,start_date:"",max_participants:"",entry_fee:"",registration_hours:""};
  const issues=tournamentFieldIssues(form,defaultConfig(),null);
  expect(issues.map(i=>i.field)).toEqual(expect.arrayContaining(["title","address","start_date","max_participants","entry_fee","registration_hours"]));
  expect(issues.find(i=>i.field==="registration_hours")?.panel).toBe("advanced");
 });
 it("validates mapped venue, generated titles and preview separately",()=>{
  const form={...valid(),title:"",auto_title:true,address:"",latitude:null,longitude:null};
  expect(tournamentFieldIssues(form,defaultConfig(),{venue_id:1})).toEqual([]);
  expect(tournamentFieldIssues({...form,auto_title:false},defaultConfig(),null,true)).toEqual([]);
 });
 it("preserves an older address without coordinates when editing another field",()=>{
  const form={...valid(),latitude:null,longitude:null};
  const original={city:form.city,address:form.address};
  expect(tournamentFieldIssues(form,defaultConfig(),null,false,original)).toEqual([]);
  expect(tournamentFieldIssues({...form,address:"新地点"},defaultConfig(),null,false,original)
    .some(i=>i.field==="address")).toBe(true);
 });
 it("rejects invalid duration, dates, double numbers and missing qualifiers",()=>{
  const cfg={...defaultConfig(),format:"groups_knockout" as const,group_count:2,qualifiers_per_group:"" as any,match_minutes:1};
  const issues=tournamentFieldIssues({...valid(),end:"08:00"},cfg,null);
  expect(issues.map(i=>i.field)).toEqual(expect.arrayContaining(["end_date","match_minutes","qualifiers_per_group"]));
  expect(issues.find(i=>i.field==="qualifiers_per_group")?.panel).toBe("rules");
  expect(tournamentFieldIssues({...valid(),max_participants:7},{...defaultConfig(),pairing:"random",discipline:"doubles"},null)[0].message).toContain("偶数");
 });
});

it.each(["3.3","4.0-3.0","3.0-","NaN"])("rejects invalid tournament NTRP %s",value=>{
 expect(tournamentFieldIssues({...valid(),level_required:value},defaultConfig(),null).some(i=>i.field==="level_required")).toBe(true);
});
it.each(["","不限","3.5","3.0–4.0"])("accepts optional tournament NTRP %s",value=>{
 expect(tournamentFieldIssues({...valid(),level_required:value},defaultConfig(),null)).toEqual([]);
});

it.each(['doubles','mixed'] as const)('requires an explicit organizer pairing policy for %s', discipline => {
 const config = {...defaultConfig(), discipline};
 expect(tournamentFieldIssues(valid(),config,null).some(i=>i.field==='pairing')).toBe(true);
 expect(tournamentFieldIssues(valid(),{...config,pairing:'fixed'},null)).toEqual([]);
 expect(tournamentFieldIssues(valid(),{...config,pairing:'random'},null)).toEqual([]);
});

it("offers four shared draw/refund cutoffs and preserves a historical custom interval", () => {
  expect(drawCutoffChoices("1").map(option => option.value)).toEqual(["1", "24", "72", "168"]);
  expect(drawCutoffChoices("3")).toContainEqual({value:"3",label:"沿用开赛前 3 小时"});
});
