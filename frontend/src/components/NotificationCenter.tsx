"use client";

import { useState } from "react";
import client from "../lib/client";
import { optimistic } from "../lib/optimistic";
import { display, rows, timeLabel, type Row } from "../lib/presentation";

function NotificationRecord({item,refresh}:{item:Row;refresh:()=>void}) {
  const [busy,setBusy]=useState(false);
  const [readNow,setReadNow]=useState(false);
  const [message,setMessage]=useState("");
  const id=display(item.notification_id,"");
  const unread=!readNow&&(item.read_at===null||item.read_at===undefined);
  async function markRead(){
    if(!id||busy||!unread)return;
    setBusy(true);
    await optimistic({
      apply:()=>{setReadNow(true);setMessage("");},
      rollback:()=>setReadNow(false),
      send:async()=>{
        const result=await client.POST("/api/v1/platform/notifications/{notification_id}/read",{
          params:{path:{notification_id:id}},
        });
        if(result.response.ok && result.data && result.data.read===true)return {ok:true};
        return {ok:false,message:result.response.status===401?"Sign in again to update this notification.":"That didn't save, so it's unread again. Try again."};
      },
      onSuccess:refresh,
      onFailure:setMessage,
    });
    setBusy(false);
  }
  return <article className="ws-note">
    <div className="ws-note-head">
      <div>
        <p className="ui-eyebrow">{display(item.event_type,"Notification")} · {display(item.severity,"normal")}</p>
        <h3>{display(item.title,"Account notification")}</h3>
      </div>
      <span className="ui-badge">{unread?"UNREAD":"READ"}</span>
    </div>
    <p>{display(item.body,"No details.")}</p>
    <footer><span>{timeLabel(item.created_at)}</span>
      {unread&&<button type="button" className="ui-btn" disabled={busy||!id} onClick={markRead}>Mark as read</button>}
    </footer>
    {message&&<p role="alert" className="ui-feedback ui-feedback--error">{message}</p>}
  </article>;
}

export function NotificationCenter({data,onChanged}:{data:Row;onChanged:()=>void}){
  const [unreadOnly,setUnreadOnly]=useState(false);
  const notifications=rows(data.notifications);
  const visible=unreadOnly?notifications.filter(n=>n.read_at==null):notifications;
  return <section className="ws-stack" aria-label="Recent notifications">
    <p className="ws-aside">Messages we&rsquo;ve sent to your account, newest first.</p>
    <div className="ui-pagination">
      <span>{notifications.length} recent records · {notifications.filter(n=>n.read_at==null).length} unread in this view</span>
      <button className="ui-btn" type="button" onClick={()=>setUnreadOnly(v=>!v)} aria-pressed={unreadOnly}>{unreadOnly?"Show recent notifications":"Show unread only"}</button>
    </div>
    {visible.length?<div className="ws-cards">{visible.map((item,i)=><NotificationRecord key={display(item.notification_id,String(i))} item={item} refresh={onChanged}/>)}</div>
     : <div className="ui-empty"><strong>No {unreadOnly?"unread":"recent"} notifications returned.</strong><p>Older notifications may not be shown.</p></div>}
  </section>;
}
